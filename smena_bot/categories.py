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
