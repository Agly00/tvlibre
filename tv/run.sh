#!/bin/sh
# Lancement de l'app télé (service tvlibre-tv).
# Par défaut : gestionnaire d'écran minimal (cage) ; mpv lit la vidéo dans sa propre fenêtre plein écran, l'interface
# (Qt) est au-dessus, fond transparent. Retour à l'ancien affichage (Qt directement sur l'écran, mpv dessiné dedans) :
#   echo eglfs | sudo tee /etc/tvlibre/affichage && sudo systemctl restart tvlibre-tv
APP="/opt/tvlibre-tv/venv/bin/python /opt/tvlibre-tv/tvlibre_tv.py"
MODE=$(cat /etc/tvlibre/affichage 2>/dev/null)
if [ "$MODE" != "eglfs" ] && command -v cage >/dev/null && command -v seatd-launch >/dev/null && command -v mpv >/dev/null; then
  echo "affichage : cage, vidéo par mpv à part"
  export TVLIBRE_VIDEO=processus
  export QT_QPA_PLATFORM=wayland QT_WAYLAND_DISABLE_WINDOWDECORATION=1
  export XDG_RUNTIME_DIR=/run/tvlibre-tv
  export WLR_LIBINPUT_NO_DEVICES=1
  # -d : sans décorations ; -s : changement de console permis (dépannage)
  exec seatd-launch -- cage -d -s -- $APP
fi
echo "affichage : Qt directement sur l'écran (eglfs)"
export QT_QPA_PLATFORM=eglfs QT_QPA_EGLFS_INTEGRATION=eglfs_kms QT_QPA_EGLFS_KMS_CONFIG=/etc/tvlibre/eglfs.json
export QT_QPA_EGLFS_HIDECURSOR=1 QT_QPA_EGLFS_KMS_ATOMIC=0 QT_QPA_EGLFS_ALWAYS_SET_MODE=1
exec $APP
