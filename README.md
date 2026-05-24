# MySQL 数据库备份工具

一个命令行工具，自动连接 MySQL 数据库，导出 SQL 并压缩，然后通过 SFTP 上传到备份服务器。

## 环境要求

- Python 3.8+
- `mysqldump` 命令行工具（MySQL 客户端自带）
- 目标备份服务器需运行 SSH/SFTP 服务

## 安装

```bash
pip install -r requirements.txt
```

## 使用方法

### 1. 准备配置文件

复制 `config.yaml` 并修改为你的实际环境：

```yaml
mysql:
  host: "127.0.0.1"
  port: 3306
  user: "root"
  password: "your_password"
  database: "your_database"

sftp:
  host: "backup-server.example.com"
  port: 22
  username: "backup_user"
  password: "sftp_password"
  remote_dir: "/backup/mysql"

backup:
  local_dir: "./backups"
  keep_local: false
  date_subdir: true
```

SFTP 认证支持两种方式：
- **密码认证**：设置 `password` 字段
- **私钥认证**：设置 `private_key` 字段（可配合 `private_key_passphrase`）

### 2. 验证配置

```bash
python backup.py -c config.yaml --dry-run
```

### 3. 执行备份

```bash
python backup.py -c config.yaml
```

### 4. 常用选项

```bash
# 显示详细日志
python backup.py -c config.yaml -v

# 备份后保留本地文件
python backup.py -c config.yaml --keep-local
```

## 备份流程

1. 使用 `mysqldump` 导出数据库为 `.sql` 文件
2. 将 `.sql` 文件压缩为 `.sql.gz`
3. 通过 SFTP 将压缩文件上传到备份服务器
4. （可选）按日期在远端创建子目录，例如 `2026-05-23/`
5. 上传后校验文件完整性
6. 默认清理本地临时文件

## 在 cron 中定时执行

```bash
# 每天凌晨 3 点执行备份
0 3 * * * /usr/bin/python3 /path/to/backup.py -c /path/to/config.yaml >> /var/log/mysql_backup.log 2>&1
```
