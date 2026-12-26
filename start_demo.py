"""一键启动本地演示（纯 Python 脚本，避免 Windows 批处理中文路径编码问题）。

在项目根目录执行：
  python start_demo.py
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def main() -> None:
    try:
        import uvicorn
    except ImportError:
        print("未安装依赖，请先运行：python -m pip install -r requirements.txt")
        raise SystemExit(1)

    print("小药盒演示已启动：http://127.0.0.1:8011  （按 Ctrl+C 停止）")
    print("安全提示：本工具仅做信息整理与提醒，不做诊断、不改剂量。")
    uvicorn.run("app.main:app", host="127.0.0.1", port=8011, reload=False)


if __name__ == "__main__":
    main()
