#!/bin/bash
# BL_GPIO_V1 supervised backlight probe - run ONLY while someone is looking at the TFT:
#   sudo bash /home/pi/hyperliquid-bot/tools/bl_probe.sh [gpio=13]
# Drives the candidate pin LOW for 10 s, HIGH for 10 s, then returns it to input. Refuses key/SPI/LCD pins.
G=${1:-13}
case " 7 8 9 10 11 17 18 20 21 22 23 24 26 27 " in *" $G "*) echo "refused: GPIO$G is a key/SPI/LCD pin"; exit 1;; esac
echo "GPIO$G LOW for 10 s - did the backlight go OFF?"; pinctrl set $G op dl; sleep 10
echo "GPIO$G HIGH for 10 s - backlight ON?"; pinctrl set $G op dh; sleep 10
pinctrl set $G ip pn; echo "GPIO$G back to input"; pinctrl get $G
