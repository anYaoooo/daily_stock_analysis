# -*- coding: utf-8 -*-
"""Compatibility entry point for fetching BTC news online."""

import sys

from src.search_service import get_search_service


def main() -> int:
    response = get_search_service().search_stock_news("BTC", "Bitcoin", max_results=25)
    if not response.success or not response.results:
        print(response.error_message or "未获取到近期 BTC 资讯", file=sys.stderr)
        return 1
    for item in response.results:
        print(f"{item.published_date} [{item.source}] {item.title}")
        print(item.url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
