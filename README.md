# 🧅 unnnpack — 嵌套压缩包一键解包工具

当你遇到这种文件结构时：

```
outer.zip
  └── inner1.zip
        └── inner2.zip
              └── actually_useful_data.txt
```

手动逐层解压太痛苦了。**unnnpack** 帮你一键剥到底。

## 支持的格式

| 格式 | 扩展名 |
|------|--------|
| ZIP | `.zip` |
| TAR | `.tar` |
| GZip TAR | `.tar.gz`, `.tgz` |
| BZip2 TAR | `.tar.bz2`, `.tbz2` |
| XZ TAR | `.tar.xz`, `.txz` |

全部使用 **Python 标准库**，零额外依赖。

## 安装

需要 Python 3.12+ 和 [UV](https://docs.astral.sh/uv/)：

```bash
git clone <repo-url> && cd unnnpack-tool
uv sync
```

> 全部依赖都在标准库内，`uv sync` 只是确认环境。

## 使用方式

### 方式 1：命令行

```bash
# 基本用法 — 解包到自动命名的目录
uv run unnnpack outer.zip

# 指定输出目录
uv run unnnpack outer.zip -o ./my_output/

# 仅查看嵌套结构，不实际解包
uv run unnnpack outer.zip --dry-run

# 保留中间临时文件（调试用）
uv run unnnpack outer.zip -k
```

### 方式 2：拖拽（Windows）

直接把压缩包文件 **拖到 `unnnpack_drop.bat` 图标上**，即可自动解包。

### 输出

- 默认输出到 `<输入文件名>_contents/` 目录
- 如果输出目录已存在，会提示是否覆盖

## 工作原理

```
输入: outer.zip
  ├─ list() → [inner.tar.gz]      1 个文件 + 是压缩包 → 🧅 剥掉
  ├─ list() → [data/]             1 个目录 → 进入查看
  │    └─ inner2.zip              1 个文件 + 是压缩包 → 🧅 剥掉
  └─ list() → [readme.txt, ...]   多个文件 → 📦 最终层，解压输出
```

## 示例

```bash
$ uv run unnnpack mystery.zip
🧅 第 1 层: mystery.zip  →  secret.tar.gz
🧅 第 2 层: secret.tar.gz  →  classified.zip
📦 最终层（共 3 层嵌套）: classified.zip  →  ./mystery_contents/
   内含 3 个条目: report.pdf, data.csv, notes.txt

✅ 完成！共剥开 3 层嵌套，最终内容在: ./mystery_contents/
```

```bash
$ uv run unnnpack mystery.zip --dry-run
🧅 第 1 层: mystery.zip  →  secret.tar.gz
🧅 第 2 层: secret.tar.gz  →  classified.zip

🏁 共 3 层嵌套（dry-run 模式，未实际解包）
```

## 限制

- 加密 ZIP：会提示输入密码；加密的 tar 格式不支持
- 混合格式可正常处理（zip 套 tar.gz 套 zip 完全没问题）
- 仅通过扩展名判断文件类型，不支持检测无扩展名的压缩包
