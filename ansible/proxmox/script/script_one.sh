# Наблюдать как выполняется upgrade OC и пакетов в реальном времени
watch -n 5 'ps -eo pid,etime,stat,cmd | grep -E "[d]o-release-upgrade|[a]pt|[d]pkg"'