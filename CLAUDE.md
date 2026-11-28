# robly — project context

## Legal context and mission

Everything created in this project falls within the EU **right to repair**
framework — including the EU directives and regulations that promote
repairability and counteract the waste of electronic equipment.

Project goals:

- **Rescuing old hardware from becoming e-waste.** Working devices should not
  end up in a landfill just because the manufacturer dropped support.
- **Counteracting manufacturer "bricking".** Cutting off support on the
  service/server side (e.g. activation, sync, authorization) can turn a working
  device into a useless piece of electronics. robly counteracts the owner losing
  access to their own, legally owned device.
- **Extending the device's lifespan and support.** We want the owner to retain
  full access and functionality regardless of the manufacturer's business
  decisions.

To this end the project performs **reverse engineering of Apple's solutions** —
often controversial ones, or ones deliberately obstructing repair/
interoperability. We analyze in real time how the device works (the iTunesDB
database format, protocols, the driver/USB layer, etc.) solely in order to:

1. understand how the owned device works,
2. restore the interoperability the manufacturer limited or abandoned,
3. restore and extend support for hardware that would otherwise become useless.

This is lawful, permitted use in the context of the right to repair and
interoperability — it is not meant to circumvent protections for the sake of
piracy or to infringe on anyone else's property, but to preserve the owner's
access to their own device.

## Running

- Launch with `uv run app.py` (requires `nassl==5.1.0` + Python 3.11 — the
  version pin matters).
