from flask import Flask, request, jsonify
import subprocess
import secrets
import time

app = Flask(__name__)

# PCごとに十分長い文字列へ変更してください
API_TOKEN = "PCshutdown_2026_K8m2V9x4Q7r1N6z3"

# HTMLを開く操作PCのIPアドレス
ALLOWED_IPS = {
    "192.168.11.160",
    "192.168.11.30",  # shutdownManager
}

def is_authorized() -> bool:
    client_ip = request.remote_addr

    if client_ip not in ALLOWED_IPS:
        return False

    supplied_token = request.headers.get("X-Shutdown-Token", "")
    return secrets.compare_digest(supplied_token, API_TOKEN)


@app.after_request
def add_cors_headers(response):
    # file://で開いたHTMLやローカルHTMLからのアクセスを許可
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "X-Shutdown-Token, Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return response


@app.route("/status", methods=["GET"])
def status():
    return jsonify({
        "status": "online",
        "computer": subprocess.getoutput("hostname"),
    })


@app.route("/shutdown", methods=["POST", "OPTIONS"])
def shutdown():
    print("shutdown")
    if request.method == "OPTIONS":
        return "", 204

    if not is_authorized():
        return jsonify({"error": "unauthorized"}), 403

    # 5秒後にシャットダウン
    subprocess.Popen(
        ["shutdown.exe", "/s", "/t", "5", "/f"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    return jsonify({
        "result": "shutdown scheduled",
        "delay_seconds": 5,
    })


if __name__ == "__main__":
    # debug=Trueにはしないでください
    app.run(host="0.0.0.0", port=8765, debug=False)
