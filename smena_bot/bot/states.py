from aiogram.fsm.state import State, StatesGroup


class WorkerReg(StatesGroup):
    consent = State()
    full_name = State()
    birth_date = State()
    phone = State()
    city = State()
    inn = State()


class EmployerReg(StatesGroup):
    consent = State()
    company_name = State()
    inn = State()
    contact_name = State()
    phone = State()
    city = State()


class CreateShift(StatesGroup):
    title = State()
    category = State()
    date = State()
    time = State()
    pay = State()
    slots = State()
    address = State()
    location = State()
    description = State()
    confirm = State()


class CheckIn(StatesGroup):
    waiting = State()


class PayoutBank(StatesGroup):
    waiting = State()
