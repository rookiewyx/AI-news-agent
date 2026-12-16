"""Start the local workspace or expose the ASGI application to Uvicorn."""
from dotenv import load_dotenv

from app.api import create_app
from app.paths import ROOT


load_dotenv(ROOT / ".env")
app = create_app()


if __name__ == "__main__":
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="启动前沿雷达")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-schedule", action="store_true", help="关闭后台轮询，保留手动采集")
    args = parser.parse_args()
    uvicorn.run(create_app(scheduler=not args.no_schedule), host="127.0.0.1", port=args.port)
