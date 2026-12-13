"""Read the project owner's design enrollment answer from the private Work Board."""
from tools import board_store

ITEM_ID = 'design-enrollment'
QUESTION_ID = 'q-design'
PROMPT = 'Enable Impeccable design review for this project?'
CHOICES = ('Yes', 'No')


def recorded_choice(common, overlay):
    """Return the owner's recorded choice, or None without matching evidence."""
    if not isinstance(overlay, dict):
        return None
    try:
        board = board_store.read_board(board_store.board_directory(), board_store.repository_key(common))
        if board is None:
            return None
        item = board['items'].get(ITEM_ID)
        if not isinstance(item, dict) or item.get('deliverable') != ITEM_ID:
            return None
        questions = item.get('questions')
        if not isinstance(questions, list):
            return None
        matching = [question for question in questions
                    if isinstance(question, dict) and question.get('id') == QUESTION_ID]
        if len(matching) != 1:
            return None
        question = matching[0]
        if (question.get('text') != PROMPT or question.get('choices') != list(CHOICES)
                or question.get('free_text_allowed') is not False
                or not board_store.text(question.get('with_owner_at'))):
            return None
        answer = question.get('answer')
        owner = (board_store.overlay_owner_name(overlay) or board_store.configured_owner_name()
                 or board_store.DEFAULT_OWNER)
        if isinstance(answer, dict) and answer.get('by') == owner and answer.get('text') in CHOICES:
            return answer['text']
    except (OSError, ValueError, RuntimeError):
        return None
    return None
