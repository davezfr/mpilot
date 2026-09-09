from __future__ import annotations


AGENT_LANGUAGE_INSTRUCTIONS = (
    "Write all user-facing prose in the language of the current conversation or latest user request, "
    "unless the user explicitly asks for another language. Never choose the reply language from English "
    "tool descriptions or compatibility fallback fields. When a payload provides message_key/message_params "
    "or agent_clarify.question_key, express that semantic meaning naturally in the conversation language and "
    "do not expose the key. Preserve media titles, identifiers, numeric choices, tables, emoji metrics, and "
    "callback values exactly where the tool contract requires them. When a tool can send delayed background "
    "notifications and accepts notification_language, set it from the current conversation language rather than "
    "from media or subtitle metadata."
)
