"""Read the complete persisted Work Board for export and mirror pushes."""
import json

from . import board_store


def read(directory, repository_key):
    board = board_store.read_board(directory, repository_key)
    if board is None:
        raise ValueError('no persisted Work Board for this repository')
    return {key: value for key, value in board.items() if key != '_relay_receipts'}


def emit(directory, repository_key):
    print(json.dumps(read(directory, repository_key), ensure_ascii=False))
