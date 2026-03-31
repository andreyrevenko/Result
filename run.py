"""
run.py — Точка входа CRM-агента Result
Запуск в CLI-режиме для тестирования и прямого использования.
Позже будет подключён к Telegram через n8n.
"""

import os
import sys

def check_dependencies():
    try:
        import anthropic
    except ImportError:
        print("❌ Нет пакета anthropic. Установите: pip install anthropic")
        sys.exit(1)

def check_api_key():
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        print("❌ Не задан ANTHROPIC_API_KEY")
        print("   Установите: export ANTHROPIC_API_KEY=sk-ant-...")
        sys.exit(1)
    return key


def run_cli():
    """Запуск агента в интерактивном CLI-режиме."""
    check_dependencies()
    check_api_key()

    from agent import CRMAgent
    agent = CRMAgent()

    print("=" * 60)
    print("  CRM-агент Result | result.ae")
    print("=" * 60)
    print("  Введите сообщение или команду.")
    print("  /reset  — сбросить контекст разговора")
    print("  /reminders — проверить напоминания")
    print("  /exit   — выход")
    print("=" * 60)
    print()

    while True:
        try:
            user_input = input("Вы: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nДо свидания!")
            break

        if not user_input:
            continue

        if user_input == "/exit":
            print("До свидания!")
            break

        elif user_input == "/reset":
            agent.reset_conversation()
            print("✅ Контекст разговора сброшен.\n")
            continue

        elif user_input == "/reminders":
            messages = agent.process_reminders()
            if messages:
                print(f"\n⏰ Напоминания ({len(messages)}):")
                for m in messages:
                    print(f"  • {m}")
            else:
                print("✅ Нет активных напоминаний.")
            print()
            continue

        print()
        response = agent.chat(user_input)
        print(f"Агент: {response}")
        print()


def run_single(message: str, user_role: str = "owner") -> str:
    """
    Одиночный вызов агента (для n8n, API и тестов).
    Каждый вызов — новый контекст (без истории разговора).
    """
    check_dependencies()
    check_api_key()

    from agent import CRMAgent
    agent = CRMAgent()
    return agent.chat(message, user_role)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        # Режим одиночного запроса: python run.py "новый лид..."
        message = " ".join(sys.argv[1:])
        print(run_single(message))
    else:
        # Интерактивный CLI
        run_cli()
