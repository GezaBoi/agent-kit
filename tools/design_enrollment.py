"""Read the project owner's design enrollment answer from the private Work Board."""
from tools import board_store

ITEM_ID = 'design-enrollment'
QUESTION_ID = 'q-design'
PROMPT = 'Enable Impeccable design review for this project?'
CHOICES = ('Yes', 'No')


def routed_question(question):
    return (question.get('text') == PROMPT and question.get('choices') == list(CHOICES)
            and question.get('free_text_allowed') is False
            and bool(board_store.text(question.get('with_owner_at'))))


def has_primary_recipient(recipients, asker):
    if not isinstance(recipients, list) or not isinstance(asker, str) or not board_store.AGENT_ID.fullmatch(asker):
        return False
    primary = [row for row in recipients if isinstance(row, dict) and row.get('kind') == 'primary']
    return len(primary) == 1 and primary[0].get('agentId') == asker


def has_answer_receipt(item, question):
    # The guarded plugin transaction stores the immutable answer and its
    # delivery plan together. Message delivery may be pending or unconfirmed.
    receipts = item.get('delivery_receipts')
    return isinstance(receipts, list) and any(
        isinstance(receipt, dict) and receipt.get('kind') == 'answer'
        and receipt.get('question_id') == QUESTION_ID
        and board_store.text(receipt.get('id'))
        and has_primary_recipient(receipt.get('recipients'), question.get('asked_by'))
        for receipt in receipts
    )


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
        if not routed_question(question) or not has_answer_receipt(item, question):
            return None
        answer = question.get('answer')
        owner = (board_store.overlay_owner_name(overlay) or board_store.configured_owner_name()
                 or board_store.DEFAULT_OWNER)
        if (isinstance(answer, dict) and answer.get('other') is not True
                and answer.get('by') == owner and answer.get('text') in CHOICES):
            return answer['text']
    except (OSError, ValueError, RuntimeError):
        return None
    return None
