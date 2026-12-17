# IP2Region offline databases

Chinese domestic IP locations use the official `py-ip2region` client. Other
locations and languages use GeoLite2. IPv4 and IPv6 data are loaded into memory
lazily, allowing the searchers to be shared across threads.

Snapshot: `20261208`, upstream commit
[`babade7432a50f33f683d30ff9f2872ce9d4ca67`](https://github.com/lionsoul2014/ip2region/tree/babade7432a50f33f683d30ff9f2872ce9d4ca67/data).
The snapshot date identifies our distribution, not the last update of every IP
record. Upstream software licensing is recorded in
[LICENSE.md](https://github.com/lionsoul2014/ip2region/blob/babade7432a50f33f683d30ff9f2872ce9d4ca67/LICENSE.md).

`bash requirements/static_files.sh` downloads the databases from the versioned
OSS directory. The startup downloader in `jms` uses the same URLs and SHA-256
checksums. Downloads are verified before replacing existing files.

| File | SHA-256 |
| --- | --- |
| `ip2region_v4_20261208.xdb` | `a29fb3e8b204dfdf45b9bc082e12845b5eaac18cd467849d2888baa9fde383c8` |
| `ip2region_v6_20261208.xdb` | `1f0be1ffbbc3e4eeef10f354e01355f22f57ec649a496a17fd602539f3d384c1` |

Lookup first checks `DATA_DIR/system/<filename>`, then this directory. An old
`ipipfree.ipdb` file is no longer used. For air-gapped deployments, extract the
versioned XDB files from `ip2region-20261208.tar.gz` into `DATA_DIR/system/` and
restart Core workers. The archive also includes source and checksum metadata
and the upstream license.
Valid custom XDB files in `DATA_DIR/system/` are never overwritten by startup.
Invalid overrides fall back to the bundled copy; if no valid XDB is available,
lookups fall back to GeoLite2. Shared database downloads use unique temporary
files and publish readable (`0644`) files only after checksum verification.

To publish a new snapshot:

1. Choose a fixed upstream commit and download both XDB files from its `data/`
   directory. Verify compatibility with `ip2region.util.verify_from_file` and
   check representative domestic, overseas, and IPv6 addresses.
2. Publish the files as `ip2region_v4.xdb` and `ip2region_v6.xdb` under a new
   `https://jms-pkg.oss-cn-beijing.aliyuncs.com/ip/ip2region/<snapshot>/` prefix.
   Include the upstream license and a manifest recording commit and checksums.
3. Update the version and checksums in `const.py` and
   `requirements/static_files.sh`, along with this document.

Versioned local filenames ensure an upgrade downloads the new snapshot rather
than silently reusing a previous database. Updates are tied to releases;
running services do not fetch upstream data automatically.

Regression sample: `120.235.190.31` resolves to `广州` (raw database result:
`中国|广东省|广州市|移动|CN`). City names omit a trailing `市` to retain the
format of historical login logs. Two-character city names such as `芒市` are
preserved.
