#!/usr/bin/env bash

SCRIPT_DIR="$(realpath "$(dirname "${BASH_SOURCE[0]}")/../..")"
REPO_DIR="$SCRIPT_DIR/zapret-latest"
source "$SCRIPT_DIR/src/lib/constants.sh"
source "$SCRIPT_DIR/src/lib/common.sh"

# Глобальные переменные
ipset="$REPO_DIR/lists/ipset-all.txt"
bipset="$REPO_DIR/lists/ipset-all.txt.backup"

# Пауза в конце действия
_ipset_pause(){
    read -p "Нажмите Enter для продолжения..."
}

# Проверка, что файл содержит реальный список, а не пустоту/заглушку
is_loaded_list(){
    local file="$1"
    [[ -s "$file" ]] || return 1
    grep -q "203.0.113.113/32" "$file" && return 1
    return 0
}

# Скачивание актуального списка ipset в бэкап (без разрыва хардлинков)
download_ipset_list(){
    local tmp
    tmp="$(mktemp)"
    local ok=false
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --max-time 60 "$IPSET_URL" -o "$tmp" && ok=true
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$tmp" --timeout=60 "$IPSET_URL" && ok=true
    fi
    if [[ "$ok" != true ]]; then
        rm -f "$tmp"
        echo "Не удалось скачать список ipset ($IPSET_URL)."
        return 1
    fi

    # Приводим переводы строк к LF и проверяем формат
    tr -d '\r' < "$tmp" > "$tmp.norm" && mv "$tmp.norm" "$tmp"
    local lines
    lines=$(wc -l < "$tmp")
    if [[ "$lines" -lt 100 ]] || grep -q "203.0.113.113/32" "$tmp" \
        || grep -Evq '^[0-9a-fA-F:.]+(/[0-9]+)?$' "$tmp"; then
        rm -f "$tmp"
        echo "Скачанный список ipset выглядит некорректно (строк: $lines)."
        return 1
    fi

    # Пишем через перенаправление в существующий файл, чтобы не разорвать хардлинк с user-lists
    cat "$tmp" > "$bipset"
    rm -f "$tmp"
    return 0
}

change_mode_ipset(){
    if [[ $# -lt 1 ]]; then
        echo "Не приложены аргументы"
        _ipset_pause
        return 0
    fi

    mode="$1"

    if [[ "$mode" == "Текущая версия конфигураций не поддерживается" ]]; then
        show_error "Текущая версия конфигураций не поддерживается. Для смены ipset режима вам следует поменять версию на более новую."
        return 0
    fi

    if [[ "$mode" == "$NONE" ]]; then
        switch_to_any
    elif [[ "$mode" == "$ANY" ]]; then
        switch_to_loaded
    else
        switch_to_none
    fi
}

switch_to_none(){
    # Сохраняем текущий реальный список в бэкап
    if is_loaded_list "$ipset"; then
        cat "$ipset" > "$bipset"
    fi
    echo "203.0.113.113/32" > "$ipset"
    echo "Выбранный режим - $(get_mode_ipset)"
    _ipset_pause
    return 0
}

switch_to_any(){
    # Усечение на месте (без rm), чтобы сохранить хардлинк с user-lists
    : > "$ipset"
    echo "Выбранный режим - $(get_mode_ipset)"
    _ipset_pause
    return 0
}

switch_to_loaded(){
    if ! is_loaded_list "$bipset"; then
        echo "Список в бэкапе отсутствует или пуст, скачиваю актуальный..."
        if ! download_ipset_list; then
            echo "Не удалось переключиться в режим Loaded."
            _ipset_pause
            return 1
        fi
    fi
    cat "$bipset" > "$ipset"
    echo "Выбранный режим - $(get_mode_ipset)"
    echo "Не забудьте перезапустить сервис, чтобы изменения применились."
    _ipset_pause
    return 0
}

update_ipset_list(){
    echo "Скачивание актуального списка ipset..."
    if ! download_ipset_list; then
        _ipset_pause
        return 1
    fi
    echo "Список ipset обновлён ($(wc -l < "$bipset") записей)."
    if [[ "$(get_mode_ipset)" != "$NONE" ]]; then
        cat "$bipset" > "$ipset"
        echo "Выбранный режим - $(get_mode_ipset)"
        echo "Не забудьте перезапустить сервис, чтобы изменения применились."
    else
        echo "Текущий режим - $NONE. Список сохранён в бэкап и применится при переключении на Loaded."
    fi
    _ipset_pause
    return 0
}

get_mode_ipset(){
    local ipset="$REPO_DIR/lists/ipset-all.txt"

    if ! [ -d "$REPO_DIR/lists" ]; then
        echo "Текущая версия конфигураций не поддерживается"
        return 0
    fi

    if ! [ -f "$ipset" ]; then
        touch "$ipset"
    fi

    if grep -q "203.0.113.113/32" "$ipset"; then
        echo "$NONE"
    elif [[ $(wc -l < "$ipset") == 0 ]]; then
        echo "$ANY"
    else
        echo "$LOADED"
    fi
}
