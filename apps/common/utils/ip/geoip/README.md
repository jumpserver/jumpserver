# GeoLite2 City offline database

GeoLite2 supplies overseas locations and non-Chinese city names. Chinese
domestic queries use IP2Region first.

The database build date is `2026-12-05` (Asia/Shanghai). The source is the
MaxMind GeoLite2 City database distributed by the
[P3TERX mirror at commit 8234a5c0c41727cb890eaca4e74ad770a1312c81](https://github.com/P3TERX/GeoLite.mmdb/tree/8234a5c0c41727cb890eaca4e74ad770a1312c81).
Database and contents copyright MaxMind, Inc. See the
[GeoLite2 EULA](https://www.maxmind.com/en/geolite2/eula) and upstream
[license information](https://github.com/P3TERX/GeoLite.mmdb/blob/main/README.md#license).

- Download: <https://jms-pkg.oss-cn-beijing.aliyuncs.com/ip/geolite2/20261205/GeoLite2-City.mmdb>
- Local filename: `GeoLite2-City_20261205.mmdb`
- SHA-256: `1ba57aa5efa7f6b10c8383599388f4ea2488a5306a7e9d98549d8bf2c0bede6c`

The build script and `jms` startup downloader use the same versioned OSS URL
and verify SHA-256 before replacing files. Old unversioned files are not used.
For an offline deployment, place the versioned local file in `DATA_DIR/system/`
and restart Core workers. Otherwise, lookup uses the copy in this directory.
Valid custom databases in `DATA_DIR/system/` are accepted without matching the
bundled snapshot checksum and are never overwritten by startup. Invalid
overrides fall back to the bundled copy, including during offline startup.

For a new snapshot, validate the MMDB metadata and representative IPv4/IPv6
lookups with the installed `geoip2` client, publish to a new OSS version prefix,
and update `const.py`, `requirements/static_files.sh`, and this document.
The OSS manifest records the source commit, database build time, and checksum.
