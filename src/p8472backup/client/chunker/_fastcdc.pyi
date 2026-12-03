from typing import Final

MAX_CHUNK_SIZE: Final[int]

def cut_offset(data: memoryview) -> int: ...
