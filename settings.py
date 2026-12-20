"""读取工具目录的 .env，兼容通用 OpenAI 协议配置和旧 CFFF 配置。"""
import os
from pathlib import Path


def read_settings(path=None):
    """读取三项模型设置；同名环境变量优先，通用组优先于旧 CFFF 组。"""
    path = Path(path) if path is not None else Path(__file__).with_name(".env")
    values = {}
    allowed = []
    for prefix in ("OPENAI_", "CFFF_"):
        for suffix in ("BASE_URL", "MODEL", "API_KEY"):
            allowed.append(prefix + suffix)
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            name, separator, value = line.partition("=")
            if separator and name.strip() in allowed:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                else:
                    value = value.split(" #", 1)[0].rstrip()
                values[name.strip()] = value
    for name in allowed:
        if name in os.environ:
            values[name] = os.environ[name]
    prefix = "OPENAI_" if values.get("OPENAI_BASE_URL") else "CFFF_"
    return tuple(values.get(prefix + suffix, "") for suffix in ("BASE_URL", "MODEL", "API_KEY"))
