"""项目包初始化。

MySQL 走 PyMySQL（纯 Python，镜像里不需要编译工具）：它把自身伪装成 MySQLdb，
Django 的 mysql 后端因此无需 mysqlclient。未安装驱动（例如纯 SQLite 环境）时直接跳过。
"""

try:  # pragma: no cover - 驱动缺失时不影响 SQLite
    import pymysql

    pymysql.install_as_MySQLdb()
except ImportError:  # pragma: no cover
    pass
