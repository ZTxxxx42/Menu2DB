"""应用配置：从 .env 与环境变量读取（OCR 本地识别 + 文本大模型结构化）。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_OCR_MODEL = "PP-OCRv6"


class Settings(BaseSettings):
    """集中配置。.env 不存在时全部使用默认值，服务仍可启动。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 应用
    app_host: str = "127.0.0.1"
    app_port: int = Field(default=8000, ge=1, le=65535)
    database_url: str = "sqlite:///data/menu2db.db"
    data_dir: Path = Path("data")
    max_upload_mb: int = Field(default=20, ge=1, le=200)
    max_pdf_pages: int = Field(default=30, ge=1, le=200)
    price_max_yuan: int = Field(default=99999, ge=1)
    recognition_mode: Literal["background", "inline"] = "background"

    # 本地 OCR（PaddleOCR MCP，stdio）
    ocr_mode: Literal["mcp", "fake"] = "mcp"
    ocr_python: str = ""
    # OCR 引擎选择；运行时以 data/ocr_settings.json 为准，此处仅作默认
    ocr_provider: str = "paddle_ppocr"
    ocr_base_url: str = ""
    ocr_api_key: str = ""
    ocr_model: str = DEFAULT_OCR_MODEL
    ocr_timeout_seconds: float = Field(default=300.0, ge=10, le=1800)
    # 中文用户名下 Paddle C++ 推理会解析失败，缓存目录必须放在纯英文路径
    ocr_cache_home: str = "C:/pdx_models"
    # OCR 运行设备：auto（交给 Paddle 自动选择）| cpu | gpu；运行时设置文件优先
    ocr_device: str = "auto"
    ocr_disable_mkldnn: bool = True
    # 启动器写入 cpu|gpu，用于判断 GPU 运行时是否已加载；开发环境为空
    menu2db_runtime: str = ""

    # 文本大模型（DeepSeek / OpenAI 兼容）
    llm_provider: Literal["deepseek", "fake"] = "deepseek"
    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: str = ""
    llm_model: str = "deepseek-flash"
    llm_json_mode: bool = True
    llm_timeout_seconds: float = Field(default=120.0, ge=5, le=600)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_concurrency: int = Field(default=2, ge=1, le=8)
    llm_image_max_edge: int = Field(default=2400, ge=512, le=4096)

    @property
    def llm_configured(self) -> bool:
        """fake 模式始终可用；真实 provider 必须有 key。"""
        return self.llm_provider == "fake" or bool(self.llm_api_key.strip())

    @property
    def ocr_configured(self) -> bool:
        return self.ocr_mode == "fake" or bool(self.ocr_python.strip())

    @property
    def batches_dir(self) -> Path:
        return Path(self.data_dir) / "batches"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
