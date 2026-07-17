"""Backburner Manager の現在のキュー数を表示するサンプル。"""

from BackburnerPy.Monitor import Monitor


MANAGER_IP = "192.168.11.30"
MANAGER_PORT = 3234


def main():
    monitor = Monitor(MANAGER_IP, MANAGER_PORT)

    try:
        monitor.open_connection()
        manager_info = monitor.get_manager_info()
        print(f"現在のキュー数: {manager_info.jobs}")
    except (ConnectionError, OSError) as error:
        print(f"Backburner Manager に接続できません: {error}")
    except (AttributeError, IndexError, TypeError, ValueError) as error:
        print(f"Manager からの応答を解析できません: {error}")
    finally:
        if hasattr(monitor, "session"):
            monitor.close_connection()


if __name__ == "__main__":
    main()
