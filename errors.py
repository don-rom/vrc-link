class UserError(Exception):
    """Помилка, текст якої можна показати людині."""


class Cancelled(Exception):
    """Завдання скасували або видалили."""
