# Configuration examples

Ready-made bridge configuration templates for the Matrix adapter. Each file
is a complete runtime configuration pairing Matrix with one or more other
MEDRE adapters, including a bidirectional route between every adapter pair.

The templates use placeholder homeserver, room, channel, and peer
identifiers. Replace them with your own values before running, and keep real
credentials out of these files: account settings resolve through MEDRE's
environment overrides or the setup commands in the
[Matrix setup guide](../docs/setup.md). The [adapter README](../README.md)
covers installation and general configuration. Partner transports document
their own credential setup and channel rules in their adapter repositories,
listed at the bottom of this page.

## Choosing an example

Start from a two-adapter pairing and grow only when you need more. The mesh
and off-grid pairings reach radios and nearby devices without internet
infrastructure; the chat platform pairings connect Matrix to networks you may
already run; the multi-adapter files show several transports sharing one
runtime and serve mainly as references for the route shape.

Every template sets `encryption_mode: plaintext` for simplicity. For
encrypted rooms, set `encryption_mode: e2ee_required` and complete the E2EE
identity setup in the
[setup guide](../docs/setup.md#token-generation-and-e2ee-identity-setup)
instead. The Bitchat pairings run through a temporary LitChat 0.2.0 headless
backend on a Linux host with BlueZ while native support is developed; see the
[Bitchat adapter](https://github.com/jeremiah-k/medre-adapter-bitchat) before
depending on them unattended.

## One-to-one mesh and off-grid pairings

| Example                                          | Adapters            | Purpose                                                          |
| ------------------------------------------------ | ------------------- | ---------------------------------------------------------------- |
| [matrix-meshtastic.yaml](matrix-meshtastic.yaml) | Matrix ↔ Meshtastic | Relay between a Matrix room and a Meshtastic radio channel       |
| [matrix-meshcore.yaml](matrix-meshcore.yaml)     | Matrix ↔ MeshCore   | Relay between a Matrix room and a MeshCore radio channel         |
| [matrix-bitchat.yaml](matrix-bitchat.yaml)       | Matrix ↔ Bitchat    | Relay between a Matrix room and Bitchat's public `#mesh` channel |
| [matrix-lxmf.yaml](matrix-lxmf.yaml)             | Matrix ↔ LXMF       | Relay between a Matrix room and an LXMF peer identity            |

## Chat platform pairings

| Example                                            | Adapters              | Purpose                                                                                                                          |
| -------------------------------------------------- | --------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| [matrix-xmpp.yaml](matrix-xmpp.yaml)               | Matrix ↔ XMPP         | Relay between a Matrix room and an XMPP multi-user chat room                                                                     |
| [matrix-simplexchat.yaml](matrix-simplexchat.yaml) | Matrix ↔ SimpleX Chat | Relay between a Matrix room and a SimpleX Chat group; raises the runtime adapter start timeout for SimpleX Chat's native startup |

## Multi-adapter reference configurations

| Example                                                                                      | Adapters                                        | Purpose                                                   |
| -------------------------------------------------------------------------------------------- | ----------------------------------------------- | --------------------------------------------------------- |
| [matrix-meshtastic-meshcore.yaml](matrix-meshtastic-meshcore.yaml)                           | Matrix + Meshtastic + MeshCore                  | Matrix room and two radio meshes; every pair bridged      |
| [matrix-xmpp-meshtastic.yaml](matrix-xmpp-meshtastic.yaml)                                   | Matrix + XMPP + Meshtastic                      | One Matrix room shared with an XMPP room and a radio mesh |
| [matrix-meshtastic-meshcore-bitchat.yaml](matrix-meshtastic-meshcore-bitchat.yaml)           | Matrix + Meshtastic + MeshCore + Bitchat        | Four transports, six routes, every pair bridged           |
| [matrix-meshtastic-meshcore-bitchat-lxmf.yaml](matrix-meshtastic-meshcore-bitchat-lxmf.yaml) | Matrix + Meshtastic + MeshCore + Bitchat + LXMF | Largest reference: five transports and ten routes         |

## Partner adapters

- [Meshtastic](https://github.com/jeremiah-k/medre-adapter-meshtastic)
- [MeshCore](https://github.com/jeremiah-k/medre-adapter-meshcore)
- [Bitchat](https://github.com/jeremiah-k/medre-adapter-bitchat) — LitChat backend requirements and Bluetooth notes
- [LXMF](https://github.com/jeremiah-k/medre-adapter-lxmf)
- [XMPP](https://github.com/jeremiah-k/medre-adapter-xmpp)
- [SimpleX Chat](https://github.com/jeremiah-k/medre-adapter-simplexchat)
