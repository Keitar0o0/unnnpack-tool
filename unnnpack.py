"""
unnnpack — 递归解包嵌套压缩文件

一键解开 N 层嵌套的压缩包（外层压缩包内仅有一个压缩包，反复嵌套）。
支持 ZIP、TAR、TAR.GZ、TAR.BZ2、TAR.XZ，全部使用 Python 标准库，零额外依赖。

特点:
  - 魔数检测: 即使扩展名被修改（如 file.zip.bak）也能正确识别
  - 混合格式: 支持 zip 套 tar.gz 套 zip 等任意组合

用法:
    uv run unnnpack <target>              # 解包到自动命名的输出目录
    uv run unnnpack <target> -o out/      # 指定输出目录
    uv run unnnpack <target> --dry-run    # 仅查看嵌套结构，不解包
    uv run unnnpack <target> -k           # 保留中间临时文件
"""

import argparse
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

# 确保 Windows 控制台下能正确输出中文（设置 UTF-8 编码）
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

__version__ = "0.2.0"

# ── 支持的压缩格式 ──────────────────────────────────────────────
ARCHIVE_EXTENSIONS: set[str] = {
    ".zip",
    ".tar",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
}

# 复合扩展名（按长度降序，优先匹配长的）
_COMPOUND_EXTS = sorted(
    [".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz2", ".txz"],
    key=len,
    reverse=True,
)

# ── 魔数签名（优先于扩展名检测）──────────────────────────────────
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_GZIP_MAGIC = b"\x1f\x8b"
_BZ2_MAGIC = b"BZh"
_XZ_MAGIC = b"\xfd7zXZ\x00"

# ── 可调参数 ─────────────────────────────────────────────────────
_PASSWORD_HISTORY = 5       # 历史密码最多回溯个数
_PASSWORD_VERIFY_BYTES = 128  # 密码验证时解密多少字节
_SEVEN_ZIP_TIMEOUT = 600    # 7z 解压超时（秒）
_SIZE_HINT_MB = 10          # 超过此大小的文件解压时显示大小提示


def _read_magic(filepath: str, size: int = 6) -> bytes:
    """读取文件头部魔数字节。"""
    try:
        with open(filepath, "rb") as f:
            return f.read(size)
    except OSError:
        return b""


def _detect_by_magic(filepath: str) -> str | None:
    """通过魔数检测压缩格式。返回 'zip' | 'tar.gz' | 'tar.bz2' | 'tar.xz' | None。"""
    magic = _read_magic(filepath, 6)
    if magic[:4] in _ZIP_MAGICS or magic[:2] == b"PK":
        return "zip"
    if magic[:2] == _GZIP_MAGIC:
        return "tar.gz"
    if magic[:3] == _BZ2_MAGIC:
        return "tar.bz2"
    if magic[:6] == _XZ_MAGIC:
        return "tar.xz"
    return None


def get_ext(name: str) -> str:
    """从文件名中提取压缩格式扩展名（支持复合扩展名如 .tar.gz）。"""
    low = name.lower()
    for ext in _COMPOUND_EXTS:
        if low.endswith(ext):
            return ext
    return Path(low).suffix


def _detect_by_ext(filepath: str) -> str | None:
    """通过扩展名检测压缩格式。返回 'zip' | 'tar.gz' | 'tar.bz2' | 'tar.xz' | 'tar' | None。"""
    name = os.path.basename(filepath)
    ext = get_ext(name)
    if ext in ARCHIVE_EXTENSIONS:
        return ext.lstrip(".")
    return None


def detect_archive(filepath: str | Path) -> str | None:
    """
    检测压缩包类型：魔数优先 → 扩展名兜底。
    返回 'zip' | 'tar.gz' | 'tar.bz2' | 'tar.xz' | 'tar' 或 None。
    """
    path = str(filepath)
    return _detect_by_magic(path) or _detect_by_ext(path)


def is_archive(filepath: str | Path) -> bool:
    """判断文件是否为已知压缩格式（魔数优先，扩展名兜底）。"""
    return detect_archive(str(filepath)) is not None


# 密码管理：记录所有成功过的密码，子压缩包自动尝试
_KNOWN_PASSWORDS: list[str] = []  # 按使用顺序排列
_FILE_PASSWORD: dict[str, str] = {}  # 每个文件的正确密码


def _try_password(zf: zipfile.ZipFile, pwd: str) -> bool:
    """尝试用密码解密 zip 中的第一个加密文件（仅解密少量字节验证，不解密整个文件）。"""
    for info in zf.infolist():
        if info.flag_bits & 0x1 and info.file_size > 0:
            try:
                zf.setpassword(pwd.encode("utf-8"))
                with zf.open(info.filename) as f:
                    f.read(_PASSWORD_VERIFY_BYTES)
                return True
            except (RuntimeError, zipfile.BadZipFile):
                return False
    return True  # 无加密文件可测试


def _resolve_password(filepath: str, zf: zipfile.ZipFile) -> str | None:
    """
    获取密码：优先精确缓存 → 尝试历史密码 → 询问用户。
    返回密码字符串，或 None 表示用户跳过。
    """
    # 1) 已知正确密码
    if filepath in _FILE_PASSWORD:
        return _FILE_PASSWORD[filepath]

    name = os.path.basename(filepath)

    # 2) 尝试历史密码（最近的优先，最多回溯 5 个）
    for pwd in reversed(_KNOWN_PASSWORDS[-_PASSWORD_HISTORY:]):
        if _try_password(zf, pwd):
            _FILE_PASSWORD[filepath] = pwd
            print(f"  [LOCK] {name} — 自动使用上级密码")
            return pwd

    # 3) 询问用户
    pwd = input(
        f"  [LOCK] 压缩包已加密: {name}\n"
        f"  请输入密码: "
    ).strip()
    if not pwd:
        return None
    # 去重：同密码移到末尾（避免重复占用历史槽位）
    if pwd in _KNOWN_PASSWORDS:
        _KNOWN_PASSWORDS.remove(pwd)
    _KNOWN_PASSWORDS.append(pwd)
    _FILE_PASSWORD[filepath] = pwd
    return pwd


# ── 错误信息翻译 ────────────────────────────────────────────────


def _friendly_error(filepath: str, exc: Exception) -> str:
    """将常见异常翻译为用户可读的中文错误提示。"""
    name = os.path.basename(filepath)

    # --- zip 相关 ---
    if isinstance(exc, zipfile.BadZipFile):
        return (
            f"文件已损坏或不是有效的 ZIP 压缩包: {name}\n"
            f"  可能原因: 下载不完整、文件被截断、或根本不是 zip 文件。"
        )
    if isinstance(exc, zipfile.LargeZipFile):
        return (
            f"ZIP 文件过大（超过 4 GB）且未启用 ZIP64 扩展: {name}\n"
            f"  请使用支持 ZIP64 的工具重新压缩。"
        )

    # --- tar 相关 ---
    if isinstance(exc, tarfile.ReadError):
        return f"无法读取压缩包（格式损坏或不支持）: {name}"
    if isinstance(exc, tarfile.CompressionError):
        return (
            f"压缩数据损坏或使用了不支持的压缩算法: {name}\n"
            f"  可能原因: 文件下载不完整，或使用了非标准的压缩方式。"
        )
    if isinstance(exc, tarfile.ExtractError):
        return (
            f"解压时被安全策略拦截（可能存在路径穿越风险）: {name}\n"
            f"  压缩包内包含可疑的文件路径（如 ../ 或绝对路径）。"
        )

    # --- 密码相关 ---
    if isinstance(exc, RuntimeError) and "password" in str(exc).lower():
        return (
            f"密码错误，无法解压加密压缩包: {name}\n"
            f"  请确认密码是否正确后重试。"
        )

    # --- 系统相关 ---
    if isinstance(exc, PermissionError):
        return f"权限不足，无法访问文件: {name}\n  请检查文件是否被其他程序占用，或尝试以管理员身份运行。"
    if isinstance(exc, FileNotFoundError):
        return f"文件未找到: {name}\n  文件可能在操作过程中被移动或删除。"
    if isinstance(exc, OSError):
        msg = str(exc).lower()
        if "no space" in msg or "disk full" in msg:
            return f"磁盘空间不足，无法解压: {name}\n  请释放磁盘空间后重试。"
        return f"系统 I/O 错误: {name}\n  {exc}"

    # --- 其他 ---
    return f"无法处理压缩包: {name}\n  {type(exc).__name__}: {exc}"


# ── 归档打开/列举/解压 ──────────────────────────────────────────


def _open_archive(filepath: str):
    """
    根据文件内容（魔数）打开压缩包，返回 (archive_obj, archive_type)。
    密码仅在该文件首次遇到时询问一次，之后自动复用。
    """
    atype = detect_archive(filepath)
    if atype is None:
        raise ValueError(
            f"无法识别压缩格式: {os.path.basename(filepath)}\n"
            f"  支持的格式: zip / tar / tar.gz / tgz / tar.bz2 / tar.xz\n"
            f"  请确认文件扩展名正确，或文件头部未被破坏。"
        )

    if atype == "zip":
        try:
            zf = zipfile.ZipFile(filepath)
        except (zipfile.BadZipFile, zipfile.LargeZipFile) as e:
            raise type(e)(_friendly_error(filepath, e)) from e
        for info in zf.infolist():
            if info.flag_bits & 0x1:
                pwd = _resolve_password(filepath, zf)
                if pwd is None:
                    zf.close()
                    print("已取消")
                    sys.exit(0)
                zf.setpassword(pwd.encode("utf-8"))
                break
        return zf, "zip"
    else:
        try:
            tf = tarfile.open(filepath, "r:*")
        except (tarfile.ReadError, tarfile.CompressionError, EOFError) as e:
            raise type(e)(_friendly_error(filepath, e)) from e
        return tf, atype


def list_archive(filepath: str) -> list[str]:
    """列出压缩包内顶层条目名称。"""
    arc, _ = _open_archive(filepath)
    try:
        if isinstance(arc, zipfile.ZipFile):
            return arc.namelist()
        else:
            return arc.getnames()
    finally:
        arc.close()


_7Z_PATH: str | None = None  # 懒加载缓存，避免每层重复扫描 PATH
_SEVEN_ZIP_SEARCHED: bool = False  # 是否已完成首次搜索


def _find_7z() -> str | None:
    """在 PATH 或常见位置查找 7z 可执行文件（首次调用后缓存）。"""
    global _7Z_PATH, _SEVEN_ZIP_SEARCHED
    if _SEVEN_ZIP_SEARCHED:
        return _7Z_PATH
    _SEVEN_ZIP_SEARCHED = True
    for name in ("7z", "7z.exe", "7za", "7za.exe"):
        path = shutil.which(name)
        if path:
            _7Z_PATH = path
            return path
    for p in (
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ):
        if os.path.isfile(p):
            _7Z_PATH = p
            return p
    return None


def _extract_with_7z(filepath: str, dest: str) -> bool:
    """
    尝试用 7z 解压压缩包（支持 zip / tar / tar.gz / tar.bz2 / tar.xz 等所有常见格式）。
    成功返回 True，7z 不可用或失败返回 False。
    """
    exe = _find_7z()
    if exe is None:
        return False

    pwd = _FILE_PASSWORD.get(filepath, "")
    cmd = [exe, "x", filepath, f"-o{dest}", "-y", "-bso0", "-bsp1"]
    if pwd:
        cmd.append(f"-p{pwd}")

    try:
        result = subprocess.run(cmd, timeout=_SEVEN_ZIP_TIMEOUT, capture_output=True, text=True)
        if result.returncode != 0:
            err = result.stderr.strip() or result.stdout.strip()
            if err:
                print(f" [7z: {err[:120]}]", end="", flush=True)
            return False
        return True
    except subprocess.TimeoutExpired:
        print(" [7z 超时]", end="", flush=True)
        return False
    except (OSError, FileNotFoundError):
        return False


def extract_archive(filepath: str, dest: str) -> None:
    """解压整个压缩包到目标目录（优先用 7z 加速，失败则回退 Python 标准库）。"""
    atype = detect_archive(filepath)
    if atype is None:
        raise ValueError(f"无法识别的压缩格式: {os.path.basename(filepath)}")

    # 快速大小提示
    file_size = os.path.getsize(filepath)
    if file_size > _SIZE_HINT_MB * 1024 * 1024:
        label = "加密，" if _FILE_PASSWORD.get(filepath) else ""
        print(f" ({label}{file_size // 1024 // 1024} MB)...", end="", flush=True)

    # ── 优先用 7z（原生 C++，支持 zip / tar / tar.gz / tar.bz2 / tar.xz）──
    if _extract_with_7z(filepath, dest):
        return

    # ── 7z 不可用或失败 → 回退 Python 标准库 ──
    if _find_7z() is not None:
        print(" (回退 Python，大文件较慢)...", end="", flush=True)

    if atype == "zip":
        try:
            arc = zipfile.ZipFile(filepath)
        except (zipfile.BadZipFile, zipfile.LargeZipFile) as e:
            raise type(e)(_friendly_error(filepath, e)) from e
        if filepath in _FILE_PASSWORD:
            arc.setpassword(_FILE_PASSWORD[filepath].encode("utf-8"))
        try:
            arc.extractall(dest)
        except NotImplementedError:
            raise NotImplementedError(
                f"不支持的加密或压缩算法: {os.path.basename(filepath)}\n"
                f"  可能使用了 AES-256 加密（Python 标准库不支持）。\n"
                f"  请用普通 ZipCrypto 方式重新加密，或先用 7z 手动解压。"
            )
        except (RuntimeError, OSError) as e:
            raise type(e)(_friendly_error(filepath, e)) from e
        finally:
            arc.close()
        return

    # tar 家族
    arc, _ = _open_archive(filepath)
    try:
        arc.extraction_filter = tarfile.data_filter  # type: ignore[attr-defined]
        arc.extractall(dest)
    except (tarfile.ExtractError, PermissionError, OSError, RuntimeError) as e:
        raise type(e)(_friendly_error(filepath, e)) from e
    finally:
        arc.close()


# ── 核心递归逻辑 ────────────────────────────────────────────────


def _classify_items(dirpath: str) -> tuple[list[str], list[str]]:
    """将目录顶层条目分为 (压缩包列表, 其他条目列表)。"""
    archives: list[str] = []
    others: list[str] = []
    for item in os.listdir(dirpath):
        item_path = os.path.join(dirpath, item)
        if os.path.isfile(item_path) and is_archive(item_path):
            archives.append(item)
        else:
            others.append(item)
    return archives, others


def _find_solo_archive_in_dir(dirpath: str) -> str | None:
    """目录内恰好仅含一个子目录且其中只有一个压缩包时，返回该压缩包路径；否则 None。"""
    items = os.listdir(dirpath)
    dirs = [i for i in items if os.path.isdir(os.path.join(dirpath, i))]
    if len(dirs) != 1:
        return None
    sub = os.path.join(dirpath, dirs[0])
    sub_archives, _ = _classify_items(sub)
    if len(sub_archives) != 1:
        return None
    return os.path.join(sub, sub_archives[0])


def _stash_move(src: str, stash: str) -> None:
    """将 src 移到 stash，先清理旧 stash（用于在层间传递剥出的内层文件）。"""
    if os.path.exists(stash):
        try:
            if os.path.isdir(stash):
                shutil.rmtree(stash, ignore_errors=True)
            else:
                os.remove(stash)
        except OSError:
            pass
    shutil.move(src, stash)


def peel(
    filepath: str,
    output_dir: str,
    temp_dir: str,
    *,
    keep_temp: bool = False,
    dry_run: bool = False,
) -> int:
    """
    递归"剥皮"嵌套压缩包。

    每次检查当前压缩包内部：
    - 若仅含 1 个条目且该条目也是压缩包 → 剥掉这一层，继续深入
    - 否则 → 这是最终层，解压全部内容到 output_dir

    返回剥掉的层数（dry-run 模式下同样计数）。
    """
    depth = 1
    current = filepath
    work_dir = os.path.join(temp_dir, "work")   # 唯一工作目录，每层复用
    stash = os.path.join(temp_dir, "next")       # 暂存剥出的内层文件

    while True:
        name = os.path.basename(current)

        if not is_archive(current):
            if depth == 1:
                print(f"[WARN] '{name}' 不是已知压缩格式，直接复制到输出目录")
                if not dry_run:
                    try:
                        os.makedirs(output_dir, exist_ok=True)
                        shutil.copy2(current, os.path.join(output_dir, name))
                    except OSError as e:
                        print(f"[ERROR] {_friendly_error(current, e)}")
                        sys.exit(1)
            return depth - 1

        # ── 读取 ──
        print(f"  读取第 {depth} 层: {name} ...", end="", flush=True)
        try:
            members = list_archive(current)
            print(f"  {len(members)} 个条目")
        except Exception as e:
            print(f"\n[ERROR] 第 {depth} 层 读取失败: {e}")
            sys.exit(1)
        if not members:
            print(f"[ERROR] 第 {depth} 层 '{name}' 是空压缩包，无法继续")
            sys.exit(1)

        # ── 解压到工作目录 ──
        print(f"  解压第 {depth} 层 ...", end="", flush=True)
        if os.path.exists(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
        os.makedirs(work_dir, exist_ok=True)
        try:
            extract_archive(current, work_dir)
            print(" 完成")
        except Exception as e:
            print(f"\n[ERROR] 第 {depth} 层 解压失败: {e}")
            sys.exit(1)

        # ── 分类 & 判断 ──
        archives, others = _classify_items(work_dir)

        # 恰好 1 个压缩包（允许有无关文件）→ 剥皮继续
        if len(archives) == 1:
            solo = archives[0]
            if others:
                tail = ", ".join(others[:3])
                if len(others) > 3:
                    tail += f" ... (+{len(others) - 3})"
                print(f"[L{depth}] {name}  ->  {solo}   [附带: {tail}]")
            else:
                print(f"[L{depth}] {name}  ->  {solo}")
            _stash_move(os.path.join(work_dir, solo), stash)
            current = stash
            depth += 1
            continue

        # 仅有一个目录，且其中恰好一个压缩包 → 剥皮继续
        solo_in_dir = _find_solo_archive_in_dir(work_dir)
        if solo_in_dir is not None:
            rel = os.path.relpath(solo_in_dir, work_dir)
            print(f"[L{depth}] {name}  ->  {rel}")
            _stash_move(solo_in_dir, stash)
            current = stash
            depth += 1
            continue

        # ── 最终层 ──
        top_items = archives + others
        item_list = ", ".join(top_items[:5])
        if len(top_items) > 5:
            item_list += "..."
        print(f"[FINAL] 最终层 (共 {depth} 层): {name}  ->  {output_dir}")
        print(f"   内含 {len(top_items)} 个条目: {item_list}")

        if dry_run:
            print("   (dry-run 模式，跳过最终解压)")
        else:
            print(f"  正在解压最终层到: {output_dir} ...", end="", flush=True)
            try:
                os.makedirs(output_dir, exist_ok=True)
                extract_archive(current, output_dir)
                print(" 完成")
            except Exception as e:
                print(f"\n[ERROR] 最终层 解压失败: {e}")
                sys.exit(1)
        break

    # ── 清理临时文件 ──
    if not keep_temp:
        for p in (work_dir, stash):
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        try:
            os.rmdir(temp_dir)
        except OSError:
            pass

    return depth


# ── CLI 入口 ─────────────────────────────────────────────────────


def _default_output(filepath: str) -> str:
    """从输入文件名推导默认输出目录名（基于已知扩展名列表，优先匹配长扩展名）。"""
    name = os.path.basename(filepath)
    low = name.lower()
    for ext in sorted(ARCHIVE_EXTENSIONS, key=len, reverse=True):
        if low.endswith(ext):
            stem = name[: -len(ext)]
            break
    else:
        stem = os.path.splitext(name)[0]
    return os.path.join(os.path.dirname(filepath) or ".", f"{stem}_contents")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="unnnpack",
        description="一键解开 N 层嵌套的压缩包（外层内部仅有一个压缩包，反复嵌套）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  uv run unnnpack outer.zip                  # 解包到 ./outer_contents/
  uv run unnnpack outer.zip -o ./result/     # 指定输出目录
  uv run unnnpack outer.zip --dry-run        # 仅查看嵌套结构
  uv run unnnpack outer.zip -k               # 保留中间临时文件
        """,
    )
    parser.add_argument("target", help="目标压缩包路径")
    parser.add_argument(
        "-o", "--output",
        default=None,
        help="输出目录（默认: <目标文件名>_contents/）",
    )
    parser.add_argument(
        "-k", "--keep-temp",
        action="store_true",
        help="保留中间解压的临时文件",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅打印嵌套结构，不实际解包",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"unnnpack v{__version__}",
    )

    args = parser.parse_args()

    target = args.target
    if not os.path.exists(target):
        print(f"[ERROR] 文件不存在: {target}")
        sys.exit(1)

    if not os.path.isfile(target):
        print(f"[ERROR] 不是一个文件: {target}")
        sys.exit(1)

    # 输出目录
    if args.output:
        output_dir = args.output
    else:
        output_dir = _default_output(target)

    # 检查输出目录是否已存在
    if os.path.exists(output_dir) and not args.dry_run:
        response = input(f"[WARN] 输出目录已存在: {output_dir}\n  覆盖? [y/N]: ")
        if response.lower() not in ("y", "yes"):
            print("已取消")
            sys.exit(0)
        try:
            shutil.rmtree(output_dir)
        except OSError as e:
            print(f"[ERROR] 无法删除旧输出目录: {e}")
            sys.exit(1)

    # 临时目录
    try:
        temp_dir = tempfile.mkdtemp(prefix="unnnpack_")
    except OSError as e:
        print(f"[ERROR] 无法创建临时目录: {e}")
        sys.exit(1)

    try:
        depth = peel(
            target,
            output_dir=output_dir,
            temp_dir=temp_dir,
            keep_temp=args.keep_temp,
            dry_run=args.dry_run,
        )
        if args.dry_run:
            print(f"\n[DONE] 共 {depth} 层嵌套 (dry-run 模式，未实际解包)")
        else:
            print(f"\n[DONE] 完成! 共剥开 {depth} 层嵌套，最终内容在: {output_dir}")
    except KeyboardInterrupt:
        print("\n[WARN] 用户中断")
        sys.exit(130)
    except Exception as e:
        print(f"\n[ERROR] 错误: {e}")
        if args.keep_temp:
            print(f"   临时文件保留在: {temp_dir}")
        sys.exit(1)
    finally:
        # 清理临时目录
        if not args.keep_temp and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
