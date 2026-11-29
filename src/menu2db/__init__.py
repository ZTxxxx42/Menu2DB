"""Menu2DB：价目表 OCR 转结构化数据。"""

__all__ = ["main"]


def main() -> None:
    """CLI 入口：启动本地 Web 服务。"""
    import uvicorn

    from .config import get_settings

    settings = get_settings()
    uvicorn.run(
        "menu2db.api:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=False,
    )
