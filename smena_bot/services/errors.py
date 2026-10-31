class DomainError(Exception):
    """Ошибка бизнес-правила. Текст безопасно показывать пользователю."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
