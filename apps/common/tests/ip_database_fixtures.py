import struct


def make_xdb(version: int = 4, city: str = '广州市') -> bytes:
    """A complete XDB with one range, readable by the official client."""
    region = f'中国|广东省|{city}|移动|CN'.encode()
    index_start = 256 + 256 * 256 * 8
    index_size = 14 if version == 4 else 38
    header = struct.pack('<HHIIIHH', 3, 1, 0, index_start, index_start, version, 4)
    vector = struct.pack('<II', index_start, index_start) * (256 * 256)
    addresses = b'\0' * (4 if version == 4 else 16) + b'\xff' * (4 if version == 4 else 16)
    segment = addresses + struct.pack('<HI', len(region), index_start + index_size)
    return header.ljust(256, b'\0') + vector + segment + region
