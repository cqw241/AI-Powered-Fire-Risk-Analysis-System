# 项目开发环境

在 Linux / WSL 下从仓库根目录开发，使用 Python 3.13 和项目内的 `.venv-linux`。同一工作区的 `.venv` 留给 Windows。

- 每个新 shell 在运行 uv 项目命令前执行 `export UV_PROJECT_ENVIRONMENT="$PWD/.venv-linux"`。首次安装或锁文件变更后使用 `uv sync --frozen`。
- 已安装依赖时可直接运行 `.venv-linux/bin/python -B -m pytest -q` 和 `.venv-linux/bin/ruff check .`。保留已有 `.env`。
- [开发规范](docs/开发规范.md)区分离线测试和会向端点发送图片的脚本。修改调查契约时同步更新 [Schema](schemas/)、[示例](examples/) 和[设计文档](docs/设计文档.md)。
