# bash completion for psplay
_psplay() {
    local cur prev
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    case "$prev" in
        --device) COMPREPLY=( $(compgen -f -- "${cur:-/dev/v4l/by-id/}") ); return ;;
        --backend) COMPREPLY=( $(compgen -W "mpv ffplay" -- "$cur") ); return ;;
        --format) COMPREPLY=( $(compgen -W "MJPEG YUYV NV12 UYVY" -- "$cur") ); return ;;
        --hwdec) COMPREPLY=( $(compgen -W "no vaapi auto" -- "$cur") ); return ;;
        --monitor) COMPREPLY=( $(compgen -W "$(hyprctl -j monitors 2>/dev/null | grep -o '"name": "[^"]*' | cut -d'"' -f4)" -- "$cur") ); return ;;
        --resolution|--fps|--audio-device|--audio-latency|--audio-delay|--wait) return ;;
    esac
    COMPREPLY=( $(compgen -W "--windowed --performance --quality --1080p --720p --resolution --fps --format --no-audio --wait --select --device --audio-device --monitor --backend --hwdec --audio-latency --audio-delay --list-devices --list-modes --doctor --benchmark --status --restart --stop --reset --uninstall --debug --no-color --version --help" -- "$cur") )
}
complete -F _psplay psplay
