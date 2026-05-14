import sys
from urllib import request

def send_message(url: str, message: str) -> None:
    data = message.encode("utf-8")
    req = request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "text/plain; charset=utf-8")
    with request.urlopen(req, timeout=5) as resp:
        resp.read()


def main() -> int:
    url = "https://ntfy.sh/Chibi-Printer-Alert"
    if len(sys.argv) > 1:
        message = " ".join(sys.argv[1:]).strip()
    else:
        message = input("Message to send: ").strip()

    if not message:
        print("No message provided.")
        return 1

    try:
        send_message(url, message)
        print("Sent.")
        return 0
    except Exception as exc:
        print(f"Send failed: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
