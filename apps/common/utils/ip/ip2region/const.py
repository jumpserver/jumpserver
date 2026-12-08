DB_VERSION = '20261208'
DB_SOURCE_COMMIT = 'babade7432a50f33f683d30ff9f2872ce9d4ca67'
DB_BASE_URL = f'https://jms-pkg.oss-cn-beijing.aliyuncs.com/ip/ip2region/{DB_VERSION}'
DB_SHA256 = {
    4: 'a29fb3e8b204dfdf45b9bc082e12845b5eaac18cd467849d2888baa9fde383c8',
    6: '1f0be1ffbbc3e4eeef10f354e01355f22f57ec649a496a17fd602539f3d384c1',
}


def get_db_filename(version: int) -> str:
    return f'ip2region_v{version}_{DB_VERSION}.xdb'
