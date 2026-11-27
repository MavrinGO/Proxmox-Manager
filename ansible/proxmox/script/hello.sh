#!/bin/bash

# Проверяем, существует ли файл .bashrc
if [ ! -f ~/.bashrc ]; then
    touch ~/.bashrc
fi

# Добавляем алиас в .bashrc, если он еще не существует
if ! grep -q "alias df='df -x tmpfs'" ~/.bashrc; then
    echo "alias df='df -x tmpfs'" >> ~/.bashrc
    echo "Алиас добавлен в .bashrc"
else
    echo "Алиас уже существует в .bashrc"
fi

# Применяем изменения
source ~/.bashrc
echo "Изменения применены"