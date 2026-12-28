# Récepteur AirPlay de TV Libre

UxPlay (https://github.com/FDH2/UxPlay, GPLv3) à la version fixée dans `relay/tvlibre_relay.py` (AIRPLAY_COMMIT),
plus `uxplay-tvlibre.patch` (même licence) : option `-ext <port>`. UxPlay n'affiche plus rien ; il transmet l'adresse de
la vidéo reçue et les commandes (pause, position, arrêt) à l'app télé, sur 127.0.0.1. Le relais le compile sur le Pi.
