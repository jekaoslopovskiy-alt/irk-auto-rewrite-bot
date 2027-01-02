from aiogram.fsm.state import State, StatesGroup


class EditPostState(StatesGroup):
    waiting_for_text = State()


class AppendPostState(StatesGroup):
    waiting_for_text = State()


class ComplaintState(StatesGroup):
    waiting_for_category = State()
    waiting_for_details = State()
    waiting_for_anonymity = State()
