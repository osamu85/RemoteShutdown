import json
import socket
import subprocess
import threading
import time
import tkinter as tk
from tkinter import messagebox
from urllib import error, request


# ============================================================
# 設定
# ============================================================

API_PORT = 8765

# 3050Server is on a different subnet, so its WOL packet is sent by this API.
SERVER_3050_WAKE_API_URL = "http://192.168.13.10:65009/api/v1/wake/3050-server"
MANAGER_API_BASE_URL = "http://192.168.11.30:8765/api/v1"

# 各リモートPCの shutdown_api.py と同じ文字列にしてください。
# 半角英数字と記号だけを使ってください。
API_TOKEN = "PCshutdown_2026_K8m2V9x4Q7r1N6z3"

# 192.168.11.x / 255.255.255.0 のLANの場合
BROADCAST_ADDRESS = "192.168.11.255"

WOL_PORT = 9

# WOL送信後、オレンジ表示を維持する最大時間（秒）
WAKING_TIMEOUT = 90

# API接続タイムアウト（秒）
API_TIMEOUT = 1.5

# pingタイムアウト（ミリ秒）
PING_TIMEOUT_MS = 800


COMPUTERS = [
    {
        "name": "render29",
        "ip": "192.168.11.29",
        "mac": "F4:B5:20:3B:01:16",
    },
    {
        "name": "render30",
        "ip": "192.168.11.30",
        "mac": "A8:A1:59:3E:E3:C5",
    },
    {
        "name": "render32",
        "ip": "192.168.11.32",
        "mac": "08:60:6E:E7:D4:EF",
    },
    {
        "name": "render33",
        "ip": "192.168.11.33",
        "mac": "A8:A1:59:3E:E5:1F",
    },
    {
        "name": "render38",
        "ip": "192.168.11.38",
        "mac": "A8:A1:59:3E:E5:3C",
    },
    {
        "name": "render40",
        "ip": "192.168.11.40",
        "mac": "3C:7C:3F:0D:78:4C",
    },
    {
        "name": "3050Server",
        "ip": "192.168.13.12",
        "mac": "A8:A1:59:64:00:5A",
    },
    # {
    #     "name": "3050Server11",
    #     "ip": "192.168.11.162",
    #     "mac": "00:E0:4C:14:34:60",
    # },
    # PCを追加する場合は以下の形式で追加します。
    # {
    #     "name": "render31",
    #     "ip": "192.168.11.31",
    #     "mac": "AA:BB:CC:DD:EE:FF",
    # },
]


# ============================================================
# 状態定義
# ============================================================

STATUS_OFFLINE = "offline"
STATUS_UNKNOWN = "unknown"
STATUS_WAKING = "waking"
STATUS_PING_ONLY = "ping_only"
STATUS_ONLINE = "online"
STATUS_CHECKING = "checking"
STATUS_SHUTTING_DOWN = "shutting_down"
STATUS_ERROR = "error"


STATUS_DISPLAY = {
    STATUS_UNKNOWN: {
        "text": "未確認",
        "background": "#eeeeee",
        "foreground": "#000000",
    },
    STATUS_OFFLINE: {
        "text": "オフライン",
        "background": "#e57373",
        "foreground": "#000000",
    },
    STATUS_WAKING: {
        "text": "PC起動中",
        "background": "#ffb74d",
        "foreground": "#000000",
    },
    STATUS_PING_ONLY: {
        "text": "Windows起動中",
        "background": "#fff176",
        "foreground": "#000000",
    },
    STATUS_ONLINE: {
        "text": "オンライン",
        "background": "#81c784",
        "foreground": "#000000",
    },
    STATUS_CHECKING: {
        "text": "確認中",
        "background": "#eeeeee",
        "foreground": "#000000",
    },
    STATUS_SHUTTING_DOWN: {
        "text": "終了処理中",
        "background": "#90a4ae",
        "foreground": "#ffffff",
    },
    STATUS_ERROR: {
        "text": "エラー",
        "background": "#ce93d8",
        "foreground": "#000000",
    },
}


# ============================================================
# 通信処理
# ============================================================

def ping_pc(ip_address: str) -> bool:
    """
    Windowsのpingコマンドで対象PCの応答を確認します。
    """
    try:
        result = subprocess.run(
            [
                "ping",
                "-n",
                "1",
                "-w",
                str(PING_TIMEOUT_MS),
                ip_address,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=3,
            check=False,
        )

        return result.returncode == 0

    except (subprocess.TimeoutExpired, OSError):
        return False


def check_api(ip_address: str) -> tuple[bool, dict]:
    """
    リモートPCの /status APIへアクセスします。

    戻り値:
        (成功したか, JSONレスポンス)
    """
    url = f"http://{ip_address}:{API_PORT}/status"

    req = request.Request(
        url=url,
        method="GET",
        headers={
            "Cache-Control": "no-cache",
        },
    )

    try:
        with request.urlopen(req, timeout=API_TIMEOUT) as response:
            if response.status != 200:
                return False, {}

            body = response.read().decode("utf-8", errors="replace")

            if not body:
                return True, {}

            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = {
                    "raw": body,
                }

            return True, data

    except (
        error.URLError,
        error.HTTPError,
        TimeoutError,
        ConnectionError,
        OSError,
    ):
        return False, {}


def determine_pc_status(
    pc: dict,
    waking_since: float | None,
) -> tuple[str, dict]:
    """
    APIとpingを使ってPC状態を判定します。

    判定順:
        API応答あり             → 緑
        ping応答あり/APIなし    → 黄色
        WOL後・応答なし         → オレンジ
        どちらも応答なし        → 赤
    """
    api_online, api_data = check_api(pc["ip"])

    if api_online:
        return STATUS_ONLINE, api_data

    ping_online = ping_pc(pc["ip"])

    if ping_online:
        return STATUS_PING_ONLY, {}

    if waking_since is not None:
        elapsed = time.time() - waking_since

        if elapsed <= WAKING_TIMEOUT:
            return STATUS_WAKING, {}

    return STATUS_OFFLINE, {}


def normalize_mac_address(mac_address: str) -> str:
    """
    MACアドレスから区切り記号を除去します。
    """
    normalized = (
        mac_address
        .replace(":", "")
        .replace("-", "")
        .replace(".", "")
        .replace(" ", "")
        .strip()
    )

    if len(normalized) != 12:
        raise ValueError(
            f"MACアドレスの長さが不正です: {mac_address}"
        )

    try:
        bytes.fromhex(normalized)
    except ValueError as exc:
        raise ValueError(
            f"MACアドレスの形式が不正です: {mac_address}"
        ) from exc

    return normalized


def send_magic_packet(mac_address: str) -> None:
    """
    WOLマジックパケットをUDPブロードキャストで送信します。
    安定性向上のため3回送ります。
    """
    normalized_mac = normalize_mac_address(mac_address)

    mac_bytes = bytes.fromhex(normalized_mac)
    magic_packet = b"\xff" * 6 + mac_bytes * 16

    with socket.socket(
        socket.AF_INET,
        socket.SOCK_DGRAM,
    ) as sock:
        sock.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_BROADCAST,
            1,
        )

        for _ in range(3):
            sock.sendto(
                magic_packet,
                (BROADCAST_ADDRESS, WOL_PORT),
            )
            time.sleep(0.15)


def send_wake_request(pc: dict) -> None:
    """Send a wake request using the method configured for the target PC."""
    if pc["name"] != "3050Server":
        send_magic_packet(pc["mac"])
        return

    req = request.Request(
        url=SERVER_3050_WAKE_API_URL,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
        },
    )

    try:
        with request.urlopen(req, timeout=3) as response:
            if response.status < 200 or response.status >= 300:
                raise RuntimeError(f"HTTP {response.status}")
    except error.HTTPError as exc:
        raise RuntimeError(
            f"3050Server wake API returned HTTP {exc.code}: {exc.reason}"
        ) from exc
    except error.URLError as exc:
        raise RuntimeError(
            f"3050Server wake API is unavailable: {exc.reason}"
        ) from exc
    except TimeoutError as exc:
        raise RuntimeError(
            "3050Server wake API timed out"
        ) from exc


def send_shutdown_request(ip_address: str) -> dict:
    """
    各PCのシャットダウンAPIへ命令を送信します。
    """
    url = f"http://{ip_address}:{API_PORT}/shutdown"

    req = request.Request(
        url=url,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Shutdown-Token": API_TOKEN,
        },
    )

    try:
        with request.urlopen(req, timeout=3) as response:
            body = response.read().decode(
                "utf-8",
                errors="replace",
            )

            if not body:
                return {}

            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return {
                    "raw": body,
                }

    except error.HTTPError as exc:
        try:
            detail = exc.read().decode(
                "utf-8",
                errors="replace",
            )
        except Exception:
            detail = ""

        raise RuntimeError(
            f"HTTP {exc.code}: {detail or exc.reason}"
        ) from exc

    except error.URLError as exc:
        raise RuntimeError(
            f"APIに接続できません: {exc.reason}"
        ) from exc

    except TimeoutError as exc:
        raise RuntimeError(
            "API接続がタイムアウトしました"
        ) from exc


# ============================================================
# GUIアプリ
# ============================================================

class PCControllerApp:
    def __init__(self, root: tk.Tk):
        self.root = root

        self.root.title("PC電源管理")
        self.root.geometry("1100x460")

        self.status_labels: dict[str, tk.Label] = {}
        self.detail_labels: dict[str, tk.Label] = {}
        self.waking_since: dict[str, float | None] = {}
        self.current_status: dict[str, str] = {}

        self.check_in_progress = False
        self.closed = False
        self.auto_shutdown_enabled: bool | None = None

        for pc in COMPUTERS:
            name = pc["name"]
            self.waking_since[name] = None
            self.current_status[name] = STATUS_UNKNOWN

        self.create_widgets()
        self.fit_initial_window()

        self.root.protocol(
            "WM_DELETE_WINDOW",
            self.on_close,
        )

    # --------------------------------------------------------
    # 画面作成
    # --------------------------------------------------------

    def fit_initial_window(self) -> None:
        """表全体が見える初期サイズにし、画面中央へ配置します。"""
        self.root.update_idletasks()

        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        width = min(
            max(1100, self.root.winfo_reqwidth()),
            screen_width - 40,
        )
        height = min(
            max(460, self.root.winfo_reqheight()),
            screen_height - 80,
        )
        x = max(0, (screen_width - width) // 2)
        y = max(0, (screen_height - height) // 2)

        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(
            min(1000, width),
            min(380, height),
        )

    def create_widgets(self) -> None:
        title_label = tk.Label(
            self.root,
            text="PC電源管理",
            font=("Yu Gothic UI", 20, "bold"),
        )
        title_label.pack(
            pady=(15, 8),
        )

        subtitle_label = tk.Label(
            self.root,
            text=(
                "赤：オフライン　"
                "オレンジ：PC起動中　"
                "黄：pingのみ応答　"
                "緑：APIオンライン"
            ),
            font=("Yu Gothic UI", 10),
        )
        subtitle_label.pack(
            pady=(0, 12),
        )

        table_frame = tk.Frame(
            self.root,
            bd=1,
            relief="solid",
        )
        table_frame.pack(
            fill="both",
            expand=True,
            padx=20,
            pady=5,
        )

        headers = [
            ("PC名", 18),
            ("IPアドレス", 17),
            ("MACアドレス", 20),
            ("状態", 16),
            ("詳細", 18),
        ]

        for column_index, (text, width) in enumerate(headers):
            label = tk.Label(
                table_frame,
                text=text,
                width=width,
                font=("Yu Gothic UI", 10, "bold"),
                bg="#dddddd",
                relief="groove",
                padx=4,
                pady=6,
            )
            label.grid(
                row=0,
                column=column_index,
                sticky="nsew",
            )

        tk.Label(
            table_frame,
            text="操作",
            width=27,
            font=("Yu Gothic UI", 10, "bold"),
            bg="#dddddd",
            relief="groove",
            padx=4,
            pady=6,
        ).grid(
            row=0,
            column=5,
            sticky="nsew",
        )

        for row_index, pc in enumerate(
            COMPUTERS,
            start=1,
        ):
            self.create_pc_row(
                table_frame,
                row_index,
                pc,
            )

        for column_index in range(6):
            table_frame.grid_columnconfigure(
                column_index,
                weight=1 if column_index == 5 else 0,
            )

        manager_frame = tk.LabelFrame(
            self.root,
            text="Backburner Manager",
            padx=10,
            pady=8,
        )
        manager_frame.pack(
            fill="x",
            padx=20,
            pady=(8, 3),
        )

        self.manager_jobs_var = tk.StringVar(
            value="ジョブ数: 未取得"
        )
        tk.Label(
            manager_frame,
            textvariable=self.manager_jobs_var,
            width=48,
            anchor="w",
        ).pack(
            side="left",
            padx=(0, 8),
        )

        self.manager_jobs_button = tk.Button(
            manager_frame,
            text="ジョブ数取得",
            width=12,
            command=self.get_manager_jobs,
        )
        self.manager_jobs_button.pack(
            side="left",
            padx=4,
        )

        tk.Label(
            manager_frame,
            text="自動シャットダウン",
            font=("Yu Gothic UI", 10, "bold"),
        ).pack(
            side="left",
            padx=(18, 6),
        )

        self.auto_shutdown_on_button = tk.Button(
            manager_frame,
            text="ON",
            width=8,
            state="disabled",
            command=lambda: self.set_manager_auto_shutdown(True),
        )
        self.auto_shutdown_on_button.pack(
            side="left",
            padx=3,
        )

        self.auto_shutdown_off_button = tk.Button(
            manager_frame,
            text="解除",
            width=8,
            state="disabled",
            command=lambda: self.set_manager_auto_shutdown(False),
        )
        self.auto_shutdown_off_button.pack(
            side="left",
            padx=3,
        )

        self.auto_shutdown_status_var = tk.StringVar(
            value="状態: 未取得"
        )
        tk.Label(
            manager_frame,
            textvariable=self.auto_shutdown_status_var,
            width=20,
            anchor="w",
        ).pack(
            side="left",
            padx=6,
        )

        self.auto_shutdown_status_button = tk.Button(
            manager_frame,
            text="状態取得",
            width=10,
            command=self.get_manager_auto_shutdown_status,
        )
        self.auto_shutdown_status_button.pack(
            side="left",
            padx=3,
        )

        bottom_frame = tk.Frame(self.root)
        bottom_frame.pack(
            fill="x",
            padx=20,
            pady=(8, 12),
        )

        tk.Button(
            bottom_frame,
            text="全PC状態確認",
            width=18,
            command=self.check_all,
        ).pack(
            side="left",
            padx=4,
        )

        tk.Button(
            bottom_frame,
            text="全PC起動",
            width=18,
            command=self.wake_all,
        ).pack(
            side="left",
            padx=4,
        )

        tk.Button(
            bottom_frame,
            text="全PCシャットダウン",
            width=20,
            command=self.shutdown_all,
        ).pack(
            side="left",
            padx=4,
        )

        self.message_var = tk.StringVar(
            value="準備完了"
        )

        message_label = tk.Label(
            self.root,
            textvariable=self.message_var,
            anchor="w",
            relief="sunken",
            padx=8,
            pady=4,
        )
        message_label.pack(
            fill="x",
            side="bottom",
        )

    def create_pc_row(
        self,
        parent: tk.Frame,
        row_index: int,
        pc: dict,
    ) -> None:
        name = pc["name"]

        tk.Label(
            parent,
            text=name,
            width=18,
            anchor="w",
            padx=6,
            pady=10,
            relief="groove",
        ).grid(
            row=row_index,
            column=0,
            sticky="nsew",
        )

        tk.Label(
            parent,
            text=pc["ip"],
            width=17,
            anchor="w",
            padx=6,
            pady=10,
            relief="groove",
        ).grid(
            row=row_index,
            column=1,
            sticky="nsew",
        )

        tk.Label(
            parent,
            text=pc["mac"],
            width=20,
            anchor="w",
            padx=6,
            pady=10,
            relief="groove",
        ).grid(
            row=row_index,
            column=2,
            sticky="nsew",
        )

        status_label = tk.Label(
            parent,
            text=STATUS_DISPLAY[STATUS_UNKNOWN]["text"],
            width=16,
            bg=STATUS_DISPLAY[STATUS_UNKNOWN]["background"],
            fg=STATUS_DISPLAY[STATUS_UNKNOWN]["foreground"],
            font=("Yu Gothic UI", 10, "bold"),
            padx=6,
            pady=10,
            relief="groove",
        )
        status_label.grid(
            row=row_index,
            column=3,
            sticky="nsew",
        )

        self.status_labels[name] = status_label

        detail_label = tk.Label(
            parent,
            text="確認ボタンで取得",
            width=18,
            anchor="w",
            padx=6,
            pady=10,
            relief="groove",
        )
        detail_label.grid(
            row=row_index,
            column=4,
            sticky="nsew",
        )

        self.detail_labels[name] = detail_label

        button_frame = tk.Frame(
            parent,
            relief="groove",
            bd=1,
        )
        button_frame.grid(
            row=row_index,
            column=5,
            sticky="nsew",
        )

        tk.Button(
            button_frame,
            text="確認",
            width=8,
            command=lambda target=pc: self.check_pc(target),
        ).pack(
            side="left",
            padx=3,
            pady=7,
        )

        tk.Button(
            button_frame,
            text="起動",
            width=8,
            command=lambda target=pc: self.wake_pc(target),
        ).pack(
            side="left",
            padx=3,
            pady=7,
        )

        tk.Button(
            button_frame,
            text="停止",
            width=8,
            command=lambda target=pc: self.shutdown_pc(target),
        ).pack(
            side="left",
            padx=3,
            pady=7,
        )

    # --------------------------------------------------------
    # 共通処理
    # --------------------------------------------------------

    def run_in_thread(
        self,
        target,
        *args,
    ) -> None:
        thread = threading.Thread(
            target=target,
            args=args,
            daemon=True,
        )
        thread.start()

    def request_manager_api(
        self,
        path: str,
        method: str = "GET",
    ) -> dict:
        req = request.Request(
            url=f"{MANAGER_API_BASE_URL}{path}",
            data=b"{}" if method == "POST" else None,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Cache-Control": "no-cache",
            },
        )
        try:
            with request.urlopen(req, timeout=5) as response:
                body = response.read().decode("utf-8", errors="replace")
                if not 200 <= response.status < 300:
                    raise RuntimeError(f"HTTP {response.status}")
                return json.loads(body) if body else {}
        except error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from exc
        except error.URLError as exc:
            raise RuntimeError(f"Manager APIに接続できません: {exc.reason}") from exc
        except TimeoutError as exc:
            raise RuntimeError("Manager APIがタイムアウトしました") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError("Manager APIの応答がJSONではありません") from exc

    def set_auto_shutdown_controls(
        self,
        enabled: bool | None,
        status_data: dict | None = None,
    ) -> None:
        self.auto_shutdown_enabled = enabled
        gray = "#d9d9d9"

        if enabled is None:
            self.auto_shutdown_on_button.config(
                state="disabled",
                bg=gray,
                disabledforeground="#777777",
            )
            self.auto_shutdown_off_button.config(
                state="disabled",
                bg=gray,
                disabledforeground="#777777",
            )
            self.auto_shutdown_status_var.set("状態: 取得失敗")
            return

        if enabled:
            self.auto_shutdown_on_button.config(
                state="disabled",
                bg=gray,
                disabledforeground="#777777",
            )
            self.auto_shutdown_off_button.config(
                state="normal",
                bg="#ffb74d",
                activebackground="#ffa726",
            )
        else:
            self.auto_shutdown_on_button.config(
                state="normal",
                bg="#81c784",
                activebackground="#66bb6a",
            )
            self.auto_shutdown_off_button.config(
                state="disabled",
                bg=gray,
                disabledforeground="#777777",
            )

        data = status_data or {}
        empty_count = data.get("empty_count", 0)
        failures = data.get("consecutive_failures", 0)
        self.auto_shutdown_status_var.set(
            f'状態: {"ON" if enabled else "OFF"} '
            f'(空:{empty_count}/3 失敗:{failures}/3)'
        )

    def get_manager_jobs(self) -> None:
        self.manager_jobs_button.config(state="disabled")
        self.manager_jobs_var.set("ジョブ数: 取得中...")
        self.run_in_thread(self._get_manager_jobs_worker)

    def _get_manager_jobs_worker(self) -> None:
        try:
            data = self.request_manager_api("/jobs/status")
            if not data.get("manager_available"):
                failures = data.get("consecutive_failures", 0)
                text = f"ジョブ数: Manager接続失敗 ({failures}/3)"
            else:
                text = (
                    f'ジョブ数: 未開始 {data.get("not_started", 0)}　'
                    f'実行中 {data.get("active", 0)}　'
                    f'対象合計 {data.get("actionable", 0)}　'
                    f'確認 {data.get("checked_at") or "不明"}'
                )
            message = "Managerのジョブ数を取得しました"
        except RuntimeError as exc:
            text = "ジョブ数: 取得失敗"
            message = str(exc)

        self.root.after(0, self.manager_jobs_var.set, text)
        self.root.after(0, self.manager_jobs_button.config, {"state": "normal"})
        self.root.after(0, self.message_var.set, message)

    def get_manager_auto_shutdown_status(self) -> None:
        self.auto_shutdown_status_button.config(state="disabled")
        self.run_in_thread(self._get_manager_auto_shutdown_status_worker)

    def _get_manager_auto_shutdown_status_worker(self) -> None:
        try:
            data = self.request_manager_api("/auto-shutdown/status")
            enabled = bool(data.get("enabled"))
            message = "自動シャットダウン状態を取得しました"
        except RuntimeError as exc:
            data = None
            enabled = None
            message = str(exc)

        self.root.after(0, self.set_auto_shutdown_controls, enabled, data)
        self.root.after(
            0,
            self.auto_shutdown_status_button.config,
            {"state": "normal"},
        )
        self.root.after(0, self.message_var.set, message)

    def set_manager_auto_shutdown(self, enabled: bool) -> None:
        self.auto_shutdown_on_button.config(state="disabled")
        self.auto_shutdown_off_button.config(state="disabled")
        action = "ON" if enabled else "解除"
        self.auto_shutdown_status_var.set(f"状態: {action}処理中...")
        self.run_in_thread(self._set_manager_auto_shutdown_worker, enabled)

    def _set_manager_auto_shutdown_worker(self, enabled: bool) -> None:
        try:
            path = "/auto-shutdown/on" if enabled else "/auto-shutdown/off"
            data = self.request_manager_api(path, method="POST")
            actual_enabled = bool(data.get("enabled"))
            message = (
                "自動シャットダウンをONにしました"
                if actual_enabled
                else "自動シャットダウンを解除しました"
            )
        except RuntimeError as exc:
            data = None
            actual_enabled = None
            message = str(exc)

        self.root.after(0, self.set_auto_shutdown_controls, actual_enabled, data)
        self.root.after(0, self.message_var.set, message)

    def set_status(
        self,
        pc_name: str,
        status: str,
        detail: str = "",
    ) -> None:
        if self.closed:
            return

        display = STATUS_DISPLAY[status]

        self.current_status[pc_name] = status

        label = self.status_labels[pc_name]
        label.config(
            text=display["text"],
            bg=display["background"],
            fg=display["foreground"],
        )

        if detail:
            self.detail_labels[pc_name].config(
                text=detail
            )
        elif status == STATUS_UNKNOWN:
            self.detail_labels[pc_name].config(
                text="確認ボタンで取得"
            )
        elif status == STATUS_OFFLINE:
            self.detail_labels[pc_name].config(
                text="応答なし"
            )
        elif status == STATUS_WAKING:
            self.detail_labels[pc_name].config(
                text="WOL送信済み"
            )
        elif status == STATUS_PING_ONLY:
            self.detail_labels[pc_name].config(
                text="API待機中"
            )
        elif status == STATUS_ONLINE:
            self.detail_labels[pc_name].config(
                text="API正常"
            )
        elif status == STATUS_CHECKING:
            self.detail_labels[pc_name].config(
                text="確認しています"
            )
        elif status == STATUS_SHUTTING_DOWN:
            self.detail_labels[pc_name].config(
                text="シャットダウン中"
            )

    def make_api_detail(
        self,
        api_data: dict,
    ) -> str:
        computer_name = api_data.get("computer")

        if computer_name:
            return f"API正常: {computer_name}"

        return "API正常"

    # --------------------------------------------------------
    # 状態確認
    # --------------------------------------------------------

    def check_pc(
        self,
        pc: dict,
    ) -> None:
        self.set_status(
            pc["name"],
            STATUS_CHECKING,
        )

        self.message_var.set(
            f'{pc["name"]}の状態を確認しています'
        )

        self.run_in_thread(
            self._check_pc_worker,
            pc,
        )

    def _check_pc_worker(
        self,
        pc: dict,
    ) -> None:
        name = pc["name"]

        status, api_data = determine_pc_status(
            pc,
            self.waking_since.get(name),
        )

        if status == STATUS_ONLINE:
            self.waking_since[name] = None

        detail = (
            self.make_api_detail(api_data)
            if status == STATUS_ONLINE
            else ""
        )

        self.root.after(
            0,
            self.set_status,
            name,
            status,
            detail,
        )

        self.root.after(
            0,
            self.message_var.set,
            f"{name}の状態確認が完了しました",
        )

    def check_all(self) -> None:
        if self.check_in_progress:
            return

        self.check_in_progress = True

        self.message_var.set(
            "全PCの状態を確認しています"
        )

        for pc in COMPUTERS:
            self.set_status(
                pc["name"],
                STATUS_CHECKING,
            )

        self.run_in_thread(
            self._check_all_worker
        )

    def _check_all_worker(self) -> None:
        for pc in COMPUTERS:
            if self.closed:
                return

            name = pc["name"]

            status, api_data = determine_pc_status(
                pc,
                self.waking_since.get(name),
            )

            if status == STATUS_ONLINE:
                self.waking_since[name] = None

            detail = (
                self.make_api_detail(api_data)
                if status == STATUS_ONLINE
                else ""
            )

            self.root.after(
                0,
                self.set_status,
                name,
                status,
                detail,
            )

        self.root.after(
            0,
            self._finish_check_all,
        )

    def _finish_check_all(self) -> None:
        self.check_in_progress = False

        online_count = sum(
            1
            for status in self.current_status.values()
            if status == STATUS_ONLINE
        )

        self.message_var.set(
            f"状態確認完了：オンライン "
            f"{online_count}/{len(COMPUTERS)} 台"
        )

    # --------------------------------------------------------
    # WOL
    # --------------------------------------------------------

    def wake_pc(
        self,
        pc: dict,
    ) -> None:
        name = pc["name"]

        if self.current_status.get(name) == STATUS_ONLINE:
            approved = messagebox.askyesno(
                "確認",
                f"{name}はすでにオンラインです。\n"
                "それでもWOLを送信しますか？",
            )

            if not approved:
                return

        self.waking_since[name] = time.time()

        self.set_status(
            name,
            STATUS_WAKING,
        )

        self.message_var.set(
            f"{name}へWOLを送信しています"
        )

        self.run_in_thread(
            self._wake_pc_worker,
            pc,
        )

    def _wake_pc_worker(
        self,
        pc: dict,
    ) -> None:
        name = pc["name"]

        try:
            send_wake_request(pc)

            self.root.after(
                0,
                self.message_var.set,
                f"{name}へマジックパケットを送信しました",
            )

            self._poll_waking_pc(pc)

        except Exception as exc:
            self.waking_since[name] = None

            self.root.after(
                0,
                self.set_status,
                name,
                STATUS_ERROR,
                str(exc),
            )

            self.root.after(
                0,
                messagebox.showerror,
                "WOL送信エラー",
                f"{name}\n\n{exc}",
            )

    def _poll_waking_pc(self, pc: dict) -> None:
        """WOL送信後のPCだけを、起動完了まで一時的に確認します。"""
        name = pc["name"]

        while not self.closed:
            waking_since = self.waking_since.get(name)
            if waking_since is None:
                return

            if time.time() - waking_since > WAKING_TIMEOUT:
                self.waking_since[name] = None
                self.root.after(
                    0,
                    self.set_status,
                    name,
                    STATUS_OFFLINE,
                    "起動確認タイムアウト",
                )
                return

            time.sleep(2)
            status, api_data = determine_pc_status(pc, waking_since)

            if status == STATUS_ONLINE:
                self.waking_since[name] = None
                self.root.after(
                    0,
                    self.set_status,
                    name,
                    status,
                    self.make_api_detail(api_data),
                )
                self.root.after(
                    0,
                    self.message_var.set,
                    f"{name}がオンラインになりました",
                )
                return

            self.root.after(
                0,
                self.set_status,
                name,
                status,
                "",
            )

    def wake_all(self) -> None:
        approved = messagebox.askyesno(
            "全PC起動",
            "登録されている全PCへ"
            "マジックパケットを送信しますか？",
        )

        if not approved:
            return

        self.run_in_thread(
            self._wake_all_worker
        )

    def _wake_all_worker(self) -> None:
        failures = []

        for pc in COMPUTERS:
            name = pc["name"]

            try:
                self.waking_since[name] = time.time()

                self.root.after(
                    0,
                    self.set_status,
                    name,
                    STATUS_WAKING,
                    "",
                )

                send_wake_request(pc)

                # 全PC起動の場合も、WOLを送ったPCだけ起動完了まで確認する
                self.run_in_thread(
                    self._poll_waking_pc,
                    pc,
                )

            except Exception as exc:
                self.waking_since[name] = None
                failures.append(
                    f"{name}: {exc}"
                )

        if failures:
            message = (
                "一部のWOL送信に失敗しました\n"
                + "\n".join(failures)
            )
        else:
            message = (
                "全PCへマジックパケットを送信しました"
            )

        self.root.after(
            0,
            self.message_var.set,
            message,
        )

    # --------------------------------------------------------
    # シャットダウン
    # --------------------------------------------------------

    def shutdown_pc(
        self,
        pc: dict,
    ) -> None:
        name = pc["name"]

        approved = messagebox.askyesno(
            "シャットダウン確認",
            f"{name}をシャットダウンしますか？\n\n"
            "未保存データが失われる可能性があります。",
        )

        if not approved:
            return

        self.set_status(
            name,
            STATUS_SHUTTING_DOWN,
        )

        self.message_var.set(
            f"{name}へシャットダウン命令を送信しています"
        )

        self.run_in_thread(
            self._shutdown_pc_worker,
            pc,
        )

    def _shutdown_pc_worker(
        self,
        pc: dict,
    ) -> None:
        name = pc["name"]

        try:
            send_shutdown_request(pc["ip"])

            self.root.after(
                0,
                self.message_var.set,
                f"{name}へシャットダウン命令を送信しました",
            )

            # シャットダウン完了を追跡
            for _ in range(30):
                if self.closed:
                    return

                time.sleep(2)

                api_online, _ = check_api(pc["ip"])
                ping_online = ping_pc(pc["ip"])

                if api_online:
                    self.root.after(
                        0,
                        self.set_status,
                        name,
                        STATUS_SHUTTING_DOWN,
                        "API応答あり",
                    )
                    continue

                if ping_online:
                    self.root.after(
                        0,
                        self.set_status,
                        name,
                        STATUS_SHUTTING_DOWN,
                        "終了待ち",
                    )
                    continue

                self.root.after(
                    0,
                    self.set_status,
                    name,
                    STATUS_OFFLINE,
                    "シャットダウン完了",
                )

                self.root.after(
                    0,
                    self.message_var.set,
                    f"{name}のシャットダウンを確認しました",
                )
                return

            self.root.after(
                0,
                self.message_var.set,
                f"{name}へ命令を送信しましたが、"
                "終了確認はタイムアウトしました",
            )

        except Exception as exc:
            self.root.after(
                0,
                self.set_status,
                name,
                STATUS_ERROR,
                str(exc),
            )

            self.root.after(
                0,
                messagebox.showerror,
                "シャットダウンエラー",
                f"{name}\n\n{exc}",
            )

    def shutdown_all(self) -> None:
        approved = messagebox.askyesno(
            "全PCシャットダウン確認",
            "登録されている全PCを"
            "シャットダウンします。\n\n"
            "未保存データが失われる可能性があります。\n"
            "本当に実行しますか？",
        )

        if not approved:
            return

        self.run_in_thread(
            self._shutdown_all_worker
        )

    def _shutdown_all_worker(self) -> None:
        failures = []
        success_count = 0

        for pc in COMPUTERS:
            name = pc["name"]

            try:
                self.root.after(
                    0,
                    self.set_status,
                    name,
                    STATUS_SHUTTING_DOWN,
                    "",
                )

                send_shutdown_request(pc["ip"])
                success_count += 1

            except Exception as exc:
                failures.append(
                    f"{name}: {exc}"
                )

                self.root.after(
                    0,
                    self.set_status,
                    name,
                    STATUS_ERROR,
                    str(exc),
                )

        if failures:
            message = (
                f"{success_count}台へ送信しました。\n"
                "失敗:\n"
                + "\n".join(failures)
            )
        else:
            message = (
                "全PCへシャットダウン命令を送信しました"
            )

        self.root.after(
            0,
            self.message_var.set,
            message,
        )

    # --------------------------------------------------------
    # 終了処理
    # --------------------------------------------------------

    def on_close(self) -> None:
        self.closed = True
        self.root.destroy()


# ============================================================
# メイン
# ============================================================

def main() -> None:
    root = tk.Tk()
    PCControllerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
