"""Read the MP4 presentation duration without loading or decoding the video."""

import os


def mp4_duration_ms(path):
    if not path:
        return None
    try:
        with open(path, 'rb') as stream:
            end = os.fstat(stream.fileno()).st_size
            in_movie = False
            for _ in range(4096):
                start = stream.tell()
                header = stream.read(8)
                if len(header) != 8 or start + 8 > end:
                    return None
                size = int.from_bytes(header[:4], 'big')
                kind = header[4:]
                if size == 1:
                    size = int.from_bytes(stream.read(8), 'big')
                elif size == 0:
                    size = end - start
                stop = start + size
                if not stream.tell() <= stop <= end:
                    return None
                if kind == b'moov' and not in_movie:
                    in_movie, end = True, stop
                    continue
                if kind == b'mvhd' and in_movie:
                    data = stream.read(min(stop - stream.tell(), 32))
                    if not data or data[0] not in (0, 1):
                        return None
                    offset, width = (12, 4) if data[0] == 0 else (20, 8)
                    if len(data) < offset + 4 + width:
                        return None
                    scale = int.from_bytes(data[offset : offset + 4], 'big')
                    ticks = int.from_bytes(data[offset + 4 : offset + 4 + width], 'big')
                    if ticks == (1 << (width * 8)) - 1:
                        return None  # ISO BMFF uses all ones for an unknown duration.
                    ms = (ticks * 1000 + scale // 2) // scale if scale else 0
                    return ms if 0 < ms <= 86400000 else None
                stream.seek(stop)
    except (OSError, ValueError, TypeError):
        return None
