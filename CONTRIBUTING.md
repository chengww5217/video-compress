# Contributing

欢迎提交 issue 和 pull request。

## 开发流程

1. 安装 [uv](https://docs.astral.sh/uv/)，然后准备环境：

   ```bash
   uv sync   # 默认以 editable 模式安装本项目，改源码无需重装
   ```

2. 修改代码并补充测试。测试用标准库 `unittest`，一个模块对应 `tests/` 下的一份文件。

3. 提交前跑一遍：

   ```bash
   uv run ruff check .
   uv run python -m unittest discover -s tests -v
   ```

4. 开 PR，说明改动的动机、行为和验证方式。CI 必须通过。

## 约定

- 提交信息沿用现有的 Conventional Commits 风格（`feat:` / `fix:` / `docs:` / `test:` 等），正文用中文。
- 日志、报错和文档默认中文；代码标识符用英文。
- 不为了过 lint 而大改无关代码，也不要把格式化噪音混进功能提交。
- 涉及编码、校验、删除原文件等行为的改动，需要说明对「不丢原片」边界的影响。

## 环境说明

- Python ≥ 3.11，开发环境默认 3.15（见 `.python-version`）。
- 集成测试需要 ffmpeg；没有 ffmpeg 时会自动跳过。建议使用带 libvmaf 的构建，这样 VMAF 相关用例也会跑到。
- 依赖变更请同时提交更新后的 `uv.lock`。
