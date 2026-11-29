#!/bin/sh
# Lancement de l'app télé (service tvlibre-tv).
# Par défaut : gestionnaire d'écran minimal (cage) ; mpv lit la vidéo dans sa propre fenêtre plein écran, l'interface
# (Qt) est au-dessus, fond transparent. Retour à l'ancien affichage (Qt directement sur l'écran, mpv dessiné dedans) :
#   echo eglfs | sudo tee /etc/tvlibre/affichage && sudo systemctl restart tvlibre-tv
APP="/opt/tvlibre-tv/venv/bin/python /opt/tvlibre-tv/tvlibre_tv.py"
MODE=$(cat /etc/tvlibre/affichage 2>/dev/null)
# Par défaut (29/11) : mpv seul maître de l'écran, interface dessinée hors écran et posée par mpv au-dessus de la
# vidéo. Autres modes : « cage » (gestionnaire d'écran), « eglfs » (Qt direct, mpv dessiné dedans).
if [ "$MODE" != "eglfs" ] && [ "$MODE" != "cage" ] && command -v mpv >/dev/null; then
  echo "affichage : mpv seul à l'écran, interface hors écran"
  export TVLIBRE_VIDEO=drm QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software
  export XDG_RUNTIME_DIR=/run/tvlibre-tv
  exec $APP
fi
if [ "$MODE" = "cage" ] && command -v cage >/dev/null && command -v seatd-launch >/dev/null && command -v mpv >/dev/null; then
  echo "affichage : cage, vidéo par mpv à part"
  export TVLIBRE_VIDEO=processus
  export QT_QPA_PLATFORM=wayland QT_WAYLAND_DISABLE_WINDOWDECORATION=1
  # Interface dessinée par le processeur (tampons en mémoire partagée) : aucune image de la puce graphique à
  # recopier pour la sortie HDMI (limitée au premier Go : « swiotlb buffer is full », noirs vus le 29/11)
  export QT_QUICK_BACKEND=software
  export XDG_RUNTIME_DIR=/run/tvlibre-tv
  export WLR_LIBINPUT_NO_DEVICES=1
  # Pas d'affichage direct d'une fenêtre par la puce d'affichage (vc4) : chaque bascule entre image composée et image
  # directe peut reconfigurer la sortie HDMI, et la télé se resynchronise (noir d'environ une seconde)
  export WLR_SCENE_DISABLE_DIRECT_SCANOUT=1
  # -d : sans décorations ; -s : changement de console permis (dépannage)
  # Accès à l'écran et au clavier : par le service seatd du système s'il tourne (le paquet seatd l'installe et
  # l'active ; seatd-launch refuse alors de démarrer le sien), sinon par un seatd lancé pour l'occasion
  if [ -S /run/seatd.sock ] || systemctl is-active -q seatd 2>/dev/null; then
    export LIBSEAT_BACKEND=seatd
    exec cage -d -s -- $APP
  fi
  exec seatd-launch -- cage -d -s -- $APP
fi
echo "affichage : Qt directement sur l'écran (eglfs)"
export QT_QPA_PLATFORM=eglfs QT_QPA_EGLFS_INTEGRATION=eglfs_kms QT_QPA_EGLFS_KMS_CONFIG=/etc/tvlibre/eglfs.json
export QT_QPA_EGLFS_HIDECURSOR=1 QT_QPA_EGLFS_KMS_ATOMIC=0 QT_QPA_EGLFS_ALWAYS_SET_MODE=1
exec $APP
