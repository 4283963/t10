#!/usr/bin/env python3
import argparse
import datetime
import gzip
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import paramiko
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def load_config(config_path: str) -> dict:
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    _validate_config(config)
    return config


def _validate_config(config: dict) -> None:
    required_sections = ["mysql", "sftp", "backup"]
    for section in required_sections:
        if section not in config:
            raise ValueError(f"配置文件缺少必需的 '{section}' 节")

    mysql = config["mysql"]
    mysql_required = ["host", "port", "user", "password", "database"]
    for key in mysql_required:
        if key not in mysql:
            raise ValueError(f"mysql 配置缺少必需字段 '{key}'")

    sftp = config["sftp"]
    sftp_required = ["host", "port", "username"]
    for key in sftp_required:
        if key not in sftp:
            raise ValueError(f"sftp 配置缺少必需字段 '{key}'")

    if "password" not in sftp and "private_key" not in sftp:
        raise ValueError("sftp 配置必须提供 'password' 或 'private_key' 之一")

    backup = config["backup"]
    if "local_dir" not in backup:
        raise ValueError("backup 配置缺少必需字段 'local_dir'")


def dump_database(mysql_config: dict, output_path: str) -> None:
    logger.info("开始导出数据库 %s@%s:%s/%s ...",
                mysql_config["user"], mysql_config["host"],
                mysql_config["port"], mysql_config["database"])

    env = os.environ.copy()
    env["MYSQL_PWD"] = str(mysql_config["password"])

    cmd = [
        "mysqldump",
        "-h", str(mysql_config["host"]),
        "-P", str(mysql_config["port"]),
        "-u", str(mysql_config["user"]),
        "--single-transaction",
        "--routines",
        "--triggers",
        "--events",
        str(mysql_config["database"]),
    ]

    if mysql_config.get("no_tablespaces", False):
        cmd.append("--no-tablespaces")

    extra_args = mysql_config.get("extra_args", "")
    if extra_args:
        cmd.extend(extra_args.split())

    logger.debug("执行命令: %s", " ".join(cmd))

    with open(output_path, "wb") as f:
        result = subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, env=env)
        f.flush()
        os.fsync(f.fileno())

    if result.returncode != 0:
        error_msg = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"mysqldump 执行失败 (退出码 {result.returncode}): {error_msg}")

    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        raise RuntimeError(f"mysqldump 执行完成但输出文件为空或不存在: {output_path}")

    size_mb = os.path.getsize(output_path) / (1024 * 1024)
    logger.info("数据库导出完成: %s (%.2f MB)", output_path, size_mb)


def compress_file(input_path: str, output_path: str) -> None:
    if not os.path.exists(input_path):
        raise RuntimeError(f"待压缩文件不存在: {input_path}")
    if os.path.getsize(input_path) == 0:
        raise RuntimeError(f"待压缩文件为空: {input_path}")

    logger.info("开始压缩文件: %s -> %s", input_path, output_path)
    with open(input_path, "rb") as f_in:
        with gzip.open(output_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
            f_out.flush()
            os.fsync(f_out.fileno())

    original_size = os.path.getsize(input_path)
    compressed_size = os.path.getsize(output_path)
    ratio = (1 - compressed_size / original_size) * 100 if original_size > 0 else 0
    logger.info("压缩完成: %.2f MB -> %.2f MB (节省 %.1f%%)",
                original_size / (1024 * 1024),
                compressed_size / (1024 * 1024),
                ratio)

    if not _validate_gzip(output_path):
        raise RuntimeError(f"压缩文件校验失败，gzip 文件可能损坏: {output_path}")

    logger.info("gzip 文件完整性校验通过")


def _validate_gzip(file_path: str) -> bool:
    try:
        with gzip.open(file_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
        return True
    except (EOFError, OSError, gzip.BadGzipFile) as e:
        logger.error("gzip 文件校验失败: %s", e)
        return False


def sftp_upload(sftp_config: dict, local_path: str, remote_dir: str) -> None:
    if not os.path.exists(local_path):
        raise RuntimeError(f"待上传文件不存在: {local_path}")
    local_size = os.path.getsize(local_path)
    if local_size == 0:
        raise RuntimeError(f"待上传文件为空: {local_path}")

    host = sftp_config["host"]
    port = int(sftp_config["port"])
    username = sftp_config["username"]
    password = sftp_config.get("password")
    private_key_path = sftp_config.get("private_key")
    remote_filename = os.path.basename(local_path)

    logger.info("正在连接 SFTP %s@%s:%s ...", username, host, port)

    transport = paramiko.Transport((host, port))
    try:
        if private_key_path:
            logger.info("使用私钥认证: %s", private_key_path)
            key = paramiko.RSAKey.from_private_key_file(
                private_key_path,
                password=sftp_config.get("private_key_passphrase"),
            )
            transport.connect(username=username, pkey=key)
        else:
            logger.info("使用密码认证")
            transport.connect(username=username, password=password)

        sftp = paramiko.SFTPClient.from_transport(transport)
        try:
            _ensure_remote_dir(sftp, remote_dir)
            remote_path = remote_dir.rstrip("/") + "/" + remote_filename
            logger.info("开始上传: %s -> %s", local_path, remote_path)
            sftp.put(local_path, remote_path)
            logger.info("上传完成: %s", remote_path)

            if sftp_config.get("verify", True):
                remote_stat = sftp.stat(remote_path)
                local_size = os.path.getsize(local_path)
                if remote_stat.st_size == local_size:
                    logger.info("校验通过: 文件大小一致 (%d bytes)", local_size)
                else:
                    logger.warning("校验警告: 本地 %d bytes vs 远端 %d bytes",
                                   local_size, remote_stat.st_size)
        finally:
            sftp.close()
    finally:
        transport.close()


def _ensure_remote_dir(sftp: paramiko.SFTPClient, remote_dir: str) -> None:
    dirs = []
    current = remote_dir.rstrip("/")
    while current and current != "/":
        try:
            sftp.stat(current)
            break
        except IOError:
            dirs.append(current)
            current = os.path.dirname(current)
    for d in reversed(dirs):
        try:
            sftp.mkdir(d)
            logger.debug("创建远端目录: %s", d)
        except IOError:
            pass


def cleanup_local_files(local_sql_path: str, keep_local: bool, local_dir: str) -> None:
    if not keep_local:
        if os.path.exists(local_sql_path):
            os.remove(local_sql_path)
            logger.info("已删除未压缩的 SQL 文件: %s", local_sql_path)
    else:
        logger.info("保留本地文件 (keep_local=true)")


def _create_sftp_transport(sftp_config: dict):
    host = sftp_config["host"]
    port = int(sftp_config["port"])
    username = sftp_config["username"]
    password = sftp_config.get("password")
    private_key_path = sftp_config.get("private_key")

    transport = paramiko.Transport((host, port))
    if private_key_path:
        logger.info("使用私钥认证: %s", private_key_path)
        key = paramiko.RSAKey.from_private_key_file(
            private_key_path,
            password=sftp_config.get("private_key_passphrase"),
        )
        transport.connect(username=username, pkey=key)
    else:
        logger.info("使用密码认证")
        transport.connect(username=username, password=password)

    return transport


def cleanup_remote_files(sftp_config: dict, remote_base_dir: str, retention_days: int, db_name: str) -> None:
    if retention_days <= 0:
        logger.info("保留天数为 0，跳过远端清理")
        return

    logger.info("正在清理 %s 上超过 %d 天的旧备份...", sftp_config["host"], retention_days)

    cutoff_time = datetime.datetime.now().timestamp() - (retention_days * 86400)
    transport = None

    try:
        transport = _create_sftp_transport(sftp_config)
        sftp = paramiko.SFTPClient.from_transport(transport)

        deleted_count = 0
        freed_bytes = 0

        try:
            entries = sftp.listdir_attr(remote_base_dir)
        except IOError:
            logger.info("远端目录 %s 不存在，跳过清理", remote_base_dir)
            return

        for entry in entries:
            entry_path = remote_base_dir.rstrip("/") + "/" + entry.filename

            if not entry.filename.endswith(".sql.gz"):
                continue
            if db_name not in entry.filename:
                continue

            if entry.st_mtime < cutoff_time:
                age_days = (datetime.datetime.now().timestamp() - entry.st_mtime) / 86400
                logger.info("删除旧备份: %s (%.1f 天前, %d bytes)",
                            entry.filename, age_days, entry.st_size)
                try:
                    sftp.remove(entry_path)
                    deleted_count += 1
                    freed_bytes += entry.st_size
                except IOError as e:
                    logger.warning("删除失败 %s: %s", entry.filename, e)

        sftp.close()

        if deleted_count > 0:
            logger.info("清理完成: 删除 %d 个文件，释放 %.2f MB 空间",
                        deleted_count, freed_bytes / (1024 * 1024))
        else:
            logger.info("清理完成: 没有需要删除的旧备份")

    finally:
        if transport:
            transport.close()


def run_backup(config_path: str) -> None:
    logger.info("=" * 60)
    logger.info("MySQL 备份工具启动")
    logger.info("=" * 60)

    config = load_config(config_path)

    mysql_cfg = config["mysql"]
    sftp_cfg = config["sftp"]
    backup_cfg = config["backup"]

    local_dir = backup_cfg["local_dir"]
    keep_local = backup_cfg.get("keep_local", False)
    db_name = mysql_cfg["database"]

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename_base = f"{db_name}_{timestamp}"
    sql_filename = f"{filename_base}.sql"
    gz_filename = f"{filename_base}.sql.gz"

    local_dir_path = Path(local_dir).expanduser().resolve()
    local_dir_path.mkdir(parents=True, exist_ok=True)

    sql_path = str(local_dir_path / sql_filename)
    gz_path = str(local_dir_path / gz_filename)

    try:
        dump_database(mysql_cfg, sql_path)
        compress_file(sql_path, gz_path)

        remote_base_dir = sftp_cfg.get("remote_dir", "/").rstrip("/")
        remote_dir = remote_base_dir
        if backup_cfg.get("date_subdir", True):
            date_folder = datetime.datetime.now().strftime("%Y-%m-%d")
            remote_dir = f"{remote_base_dir}/{date_folder}"

        sftp_upload(sftp_cfg, gz_path, remote_dir)

        retention_days = backup_cfg.get("retention_days", 7)
        cleanup_remote_files(sftp_cfg, remote_base_dir, retention_days, db_name)

        cleanup_local_files(sql_path, keep_local, str(local_dir_path))

        if not keep_local:
            if os.path.exists(gz_path):
                os.remove(gz_path)
                logger.info("已删除本地压缩文件: %s", gz_path)

        logger.info("=" * 60)
        logger.info("备份成功完成!")
        logger.info("=" * 60)

    except Exception as e:
        logger.error("备份失败: %s", e)
        for f in [sql_path, gz_path]:
            if os.path.exists(f) and not keep_local:
                os.remove(f)
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="MySQL 数据库备份工具 - 自动导出、压缩并通过 SFTP 上传",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  %(prog)s -c config.yaml
  %(prog)s --config /path/to/config.yaml --dry-run
  %(prog)s -c config.yaml --keep-local
        """,
    )
    parser.add_argument(
        "-c", "--config",
        required=True,
        help="配置文件路径 (YAML 格式)",
    )
    parser.add_argument(
        "--keep-local",
        action="store_true",
        help="备份完成后保留本地文件",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅验证配置，不执行实际备份",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="显示调试日志",
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.dry_run:
        logger.info("Dry-run 模式: 正在验证配置...")
        config = load_config(args.config)
        logger.info("配置验证通过!")
        logger.info("MySQL: %s@%s:%s/%s",
                     config["mysql"]["user"],
                     config["mysql"]["host"],
                     config["mysql"]["port"],
                     config["mysql"]["database"])
        logger.info("SFTP: %s@%s:%s",
                     config["sftp"]["username"],
                     config["sftp"]["host"],
                     config["sftp"]["port"])
        logger.info("本地目录: %s", config["backup"]["local_dir"])
        retention = config["backup"].get("retention_days", 7)
        logger.info("备份保留: %d 天", retention)
        return

    run_backup(args.config)


if __name__ == "__main__":
    main()
