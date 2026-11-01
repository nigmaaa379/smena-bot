CATEGORIES: dict[str, str] = {
    "warehouse": "📦 Склад и сборка заказов",
    "hospitality": "🏨 Отели и гостиницы",
    "food": "🍽 Кафе и рестораны",
    "cleaning": "🧹 Клининг",
    "retail": "🛒 Магазины",
    "agro": "🍇 Сельское хозяйство",
    "construction": "🏗 Стройка и разнорабочие",
    "promo": "📣 Промо и мероприятия",
    "delivery": "🚲 Доставка",
}


def category_title(code: str) -> str:
    return CATEGORIES.get(code, code)


def plain_title(code: str) -> str:
    """Название без эмодзи — для приложения, где у категорий свои иконки."""
    title = category_title(code)
    head, _, rest = title.partition(" ")
    return rest if rest and not head.isalnum() else title
