# Automated Filament Control (AFC) Klipper Add-on

[![Nightly Tests](https://github.com/AFCProject/AFC-Klipper-Add-On/actions/workflows/nightly.yaml/badge.svg)](https://github.com/AFCProject/AFC-Klipper-Add-On/actions/workflows/nightly.yaml)

This Klipper plugin is for use with modern filament control systems such as BoxTurtle, NightOwl etc.

More information about BoxTurtle can be found [here](https://github.com/ArmoredTurtle/BoxTurtle)

Further information to include command references can be found [here](https://www.afcproject.dev/).

## Usage

Usage instructions for the `install-afc.sh` script can be shown by running:

```bash
./install-afc.sh -h
```

## Installation

To install this plugin, you should have the following pre-requisites installed:

1. Klipper
2. Moonraker
3. WebUI (Mainsail or Fluidd)
4. Python >= 3.8
   

To install this plugin, you can use the following commands from the users home directory:

```bash
cd ~
git clone https://github.com/AFCProject/AFC-Klipper-Add-On.git
cd AFC-Klipper-Add-On
./install-afc.sh
```

Full options for the `install-afc.sh` script can be found by running the following command:

```bash
./install-afc.sh -h
```

## Updates

To update the AFC plugin software, you can simply run the following command:

```bash
cd AFC-Klipper-Add-On
./install-afc.sh
```

The update process should be non-destructive and will not overwrite any existing configuration files without your permission.
If you run into an issue due to a specific configuration, you may need to comment out the AFC plugin software and re-run the `install-afc.sh` script.

This can be accomplished by commenting out the following lines in your `printer.cfg` file:

```cfg
[include AFC/*.cfg]
```

Once the plugin is updated, please uncomment the lines in your `printer.cfg` file (if applicable).

## Documentation

Further documentation on the plugin, it's various commands and configuration references can be found [here](https://www.afcproject.dev/).

Armored Turtle Configuration / Build Manuals [here](https://armoredturtle.xyz/)
## Support

[![Join me on Discord](https://discord.com/api/guilds/1495561254293471282/widget.png?style=banner2)](https://discord.gg/z2tgWEnfDT)

## Support via Donations
AFC-Klipper-Add-On plugin is fully open source and comes at not cost to the user. If you feel that you would like to contribute by donating, please use the following links below.

<a href="https://www.buymeacoffee.com/afcproject" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/default-orange.png" alt="Buy Me A Coffee" height="41" width="174"></a>

## Attributions

AFC builds on top of, and includes code adapted from, several other open source projects:

- [Klipper](https://github.com/Klipper3d/klipper) and [Kalico](https://github.com/KalicoCrew/kalico) - the firmware AFC is an add-on for, and the base this project is built on.
- [Kobra-S1/ACEPRO](https://github.com/Kobra-S1/ACEPRO) - implementation of ACE commands used in `extras/AFC_ACE.py`.
- [decay71/multiace](https://github.com/decay71/multiace) - implementation of ACE2 commands used in `extras/AFC_ACE2.py`.
- [OpenAMSOrg/klipper_openams](https://github.com/OpenAMSOrg/klipper_openams) - code inspiration for `extras/AFC_OpenAMS.py`.
- [Frix-x/klippain-shaketune](https://github.com/Frix-x/klippain-shaketune) - code modified for use in `extras/AFC_functions.py`.
- [viesturz/klipper-toolchanger](https://github.com/viesturz/klipper-toolchanger) - toolchanging code adapted for `lib/src/afc_lib/unit/ktc/ktc.py`, and the rounded path code adapted for `extras/AFC_rounded_path.py`.
