class DomainError(Exception):
    """Ошибка бизнес-правила. Текст безопасно показывать пользователю.

    `code` — машиночитаемый вид ошибки для REST API; бот использует только `message`."""

    code = "rule_violation"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFoundError(DomainError):
    """Объект не найден или принадлежит другому пользователю (не раскрываем, что он есть)."""

    code = "not_found"


class PermissionDeniedError(DomainError):
    """Действие запрещено для роли или состояния аккаунта."""

    code = "forbidden"


class ConflictError(DomainError):
    """Состояние объекта уже изменилось или противоречит действию (повтор, гонка, дубль)."""

    code = "conflict"
