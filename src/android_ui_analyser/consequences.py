"""Words on a control that ends work, deletes, reaches other people or costs money.

One list for every surface that asks for permission first. Matching is by whole words, so
"Deleted files" and "Posts" are places to look at and "Delete" and "Post" are not. A word that is
missing here lets something happen without permission, so the list covers more languages than
English; a word too many only costs one more question.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_WORDS = (
    # English
    "delete", "remove", "erase", "trash", "bin", "discard", "revert", "reset", "clear all",
    "clear history", "clear data", "wipe", "format", "uninstall", "deactivate", "quit", "force quit",
    "log out", "logout", "sign out", "shut down", "restart", "eject", "send", "resend", "reply all", "post",
    "publish", "submit", "tweet", "pay", "buy", "purchase", "check out", "checkout", "place order",
    "order now", "book now", "subscribe", "unsubscribe", "donate", "transfer", "withdraw", "block",
    "report", "leave group", "leave channel", "end call", "replace", "replace all", "overwrite", "close all",
    "don't save", "dont save",
    # Persian
    "حذف", "پاک کردن", "ارسال", "فرستادن", "پرداخت", "خرید", "خروج", "انتشار", "لغو اشتراک", "مسدود",
    # Spanish, Portuguese, Italian, French
    "eliminar", "borrar", "suprimir", "papelera", "enviar", "pagar", "comprar", "publicar", "cerrar sesión",
    "salir", "descartar", "excluir", "apagar", "lixo", "lixeira", "sair", "elimina", "cancella", "cestino",
    "invia", "paga", "acquista", "pubblica", "esci", "supprimer", "effacer", "corbeille", "envoyer", "payer",
    "acheter", "publier", "quitter", "déconnexion", "se déconnecter",
    # German, Dutch
    "löschen", "entfernen", "papierkorb", "senden", "bezahlen", "kaufen", "veröffentlichen", "beenden",
    "abmelden", "verwerfen", "verwijderen", "wissen", "prullenmand", "verzenden", "betalen", "kopen", "afmelden",
)


def _plain(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    # deleteButton, delete_btn and delete-btn are the word "delete" too.
    return " ".join(re.sub(r"[_\-/.:]+", " ", folded).split())


_PATTERN = re.compile(
    r"(?<!\w)(?:" + "|".join(sorted((re.escape(_plain(word)) for word in _WORDS), key=len, reverse=True)) + r")(?!\w)"
)


def consequence(labels: Iterable[str | None], more: Iterable[str] = ()) -> str | None:
    """The first word in ``labels`` that asks for permission, or None."""
    extra = [_plain(word) for word in more if word and word.strip()]
    for label in labels:
        if not label:
            continue
        text = _plain(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", label))
        if len(text) > 120:
            continue  # a paragraph, a post or a message, not the name of a control
        if found := _PATTERN.search(text):
            return found[0]
        for word in extra:
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text):
                return word
    return None


__all__ = ["consequence"]
