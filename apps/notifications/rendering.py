from datetime import datetime

from django.utils import timezone
from django.utils.html import format_html
from markdownify import MarkdownConverter

from common.utils import convert_html_to_markdown


def format_server_time(value: datetime) -> str:
    local = timezone.localtime(value, timezone.get_default_timezone())
    return local.strftime('%Y-%m-%d %H:%M:%S UTC%:z')


def notification_time(value: datetime | None) -> str:
    """Keep the instant for site messages and a readable fallback for external channels."""
    if value is None:
        return ''
    return format_html(
        '<time data-jms-local datetime="{}">{}</time>',
        value.isoformat(), format_server_time(value),
    )


class SiteMessageConverter(MarkdownConverter):
    def convert_soup(self, soup):
        _normalize_legacy_ticket_html(soup)
        return super().convert_soup(soup)

    def convert_time(self, el, text, parent_tags):
        if not el.has_attr('data-jms-local'):
            return text
        try:
            value = datetime.fromisoformat(el.get('datetime', ''))
            return timezone.localtime(value).strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, OverflowError):
            return text


def render_site_message(message: str) -> str:
    # Keep native Markdown unchanged.
    if '<' not in message:
        return message
    return convert_html_to_markdown(message, converter_class=SiteMessageConverter)


def _normalize_legacy_ticket_html(soup):
    container = soup.select_one('.ticket-container')
    if not container or container.select_one('ul.field-list'):
        return

    cards = container.select('div.card')
    if not cards:
        return

    title = container.select_one('h1.title')
    if title and getattr(title.find_next_sibling(), 'name', None) != 'hr':
        title.insert_after(soup.new_tag('hr'))

    for card in cards:
        field_groups = card.select('p.field-group')
        if not field_groups:
            continue

        field_list = soup.new_tag('ul', attrs={'class': 'field-list'})
        for group in field_groups:
            item = soup.new_tag('li', attrs={'class': 'field-group'})
            name = group.select_one('.field-name strong')
            value = group.select_one('.field-value')
            if name:
                name['class'] = 'field-name'
                item.append(name.extract())
            if value:
                item.append(' ')
                item.append(value.extract())
            field_list.append(item)

        field_groups[0].insert_before(field_list)
        for group in field_groups:
            group.decompose()

        if getattr(card.find_next_sibling(), 'name', None) != 'hr':
            card.insert_after(soup.new_tag('hr'))
