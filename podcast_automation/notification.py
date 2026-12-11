"""Formatação de anúncios de publicação."""


def publication_text(episode, campaign, links, season, number):
    code = (
        f"S{int(season):02d}E{int(number):02d}"
        if season is not None and number is not None
        else ""
    )
    links = links or {}
    entries = {
        "MP3": links.get("MP3"),
        "RSS": links.get("RSS"),
        "TRANSCRIÇÃO": links.get("Transcrições gerais") or links.get("Transcrição TXT"),
    }
    lines = [" - ".join(part for part in (campaign, code, episode) if part)]
    lines.extend(
        f"{label}: {url}"
        for label, url in entries.items()
        if isinstance(url, str) and url.startswith(("https://", "http://"))
    )
    return "\n".join(lines)


def message_parts(text, limit, service):
    message = ""
    for line in text.splitlines():
        if len(line) > limit:
            raise ValueError(
                f"Um link de publicação excede o limite de mensagem da plataforma {service}."
            )
        if message and len(message) + len(line) + 1 > limit:
            yield message
            message = ""
        message = (message + "\n" + line).strip()
    if message:
        yield message
