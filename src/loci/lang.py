"""Language packs (English and Portuguese): stopwords, durable-rule cues, and directives.

Every pattern runs on text already passed through schema.normalize_text (lowercase, no accents).
To support another language, extend the sets and alternations here; nothing else is
language-specific besides the editable alias groups in aliases.py.
"""
from __future__ import annotations

import re


# Ignored when comparing the content of two records.
STOPWORDS = {
    # Portuguese
    "a", "o", "os", "as", "um", "uma", "de", "do", "da", "dos", "das", "em", "no", "na",
    "nos", "nas", "para", "por", "com", "sem", "que", "se", "ao", "aos", "e", "ou", "nao",
    "mas", "como", "mais", "menos", "ser", "ter", "foi", "sao", "este", "esta", "isso",
    # English
    "the", "and", "or", "for", "with", "without", "to", "of", "in", "on", "is", "are",
    "not", "but", "this", "that", "from", "was", "were", "has", "have", "its",
}

# Ignored in search queries. Shorter on purpose: a query word dropped here can never match.
QUERY_STOPWORDS = {
    # Portuguese
    "a", "o", "os", "as", "um", "uma", "de", "do", "da", "dos", "das", "em", "no", "na",
    "nos", "nas", "para", "pra", "por", "com", "sem", "que", "se", "ao", "aos", "e", "ou",
    "qual", "quais", "onde", "como", "posso", "precisa", "usar", "pelo", "pela", "seu", "sua",
    # English
    "the", "and", "or", "for", "with", "to", "of", "in", "on", "is", "are", "how", "what",
    "an", "i", "my", "we", "you", "it", "this", "that", "can", "should", "does", "did",
    "where", "when", "which", "from", "be",
}

_DONT = r"(?:do\s+not|don['’]?t)"

# The user is stating a lasting preference or correcting the agent.
DURABLE_CUES = re.compile(
    r"\b(?:sempre|nunca|nao\s+quero|de\s+agora\s+em\s+diante|faca\s+assim|pare\s+de|lembre(?:\s+disso|\s+que)?"
    rf"|always|never|from\s+now\s+on|i\s+{_DONT}\s+want|stop\s+\w+ing|remember\s+(?:this|that|to))\b"
)

# Wording that makes a new record a rule when no kind is given.
RULE_CUES = re.compile(DURABLE_CUES.pattern + r"|\b(?:proibido|obrigatorio|prefiro|i\s+prefer|forbidden|mandatory)\b")

# Wording that makes a new record a pointer to repository docs.
POINTER_CUES = re.compile(r"\b(?:leia|consulte|veja|read|see|check)\s+(?:the\s+)?(?:wiki/|docs?/|agents\.md|readme|contributing)")

# A prohibition takes its verb with it: "never use" must not also read as the demand "use".
_VERBS = r"(?:use|usar|faca|fazer|comite|commitar|adicione|adicionar|envie|enviar|add|send)"
PROHIBITION = re.compile(
    rf"\b(?:(?:nunca|evite|evitar|never|avoid|{_DONT})(?:\s+{_VERBS})?|nao\s+{_VERBS}|proibido|forbidden)\b"
)
OBLIGATION = re.compile(
    r"\b(?:sempre|obrigatorio|use|usar|faca|fazer|adicione|adicionar|envie|enviar"
    r"|always|must|mandatory|add|send)\b"
)
EXCLUSIVE = re.compile(r"\b(?:so|somente|apenas|only|exclusively)\b")

# "without X" against "with X". English "no X" is left out: "no" is a Portuguese preposition.
WITHOUT = re.compile(r"\b(?:sem|without)\s+(?:a\s+|the\s+|any\s+|nenhum\s+|nenhuma\s+)?([a-z]{4,})")
WITH = re.compile(r"\b(?:com|incluir|inclua|with|include)\s+(?:a\s+|o\s+|the\s+|um\s+|uma\s+)?([a-z]{4,})")

# Drops "replaces the rule ..." clauses, so an old directive quoted in a body is not compared.
SUPERSEDED_MENTION = re.compile(
    r"(?:substitui\s+(?:a\s+regra|o\s+titulo|o\s+registro)|(?:replaces|supersedes)\s+the\s+(?:rule|record))[^.]*\.?",
    re.IGNORECASE,
)
