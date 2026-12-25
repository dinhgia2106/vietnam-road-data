# Vietnam road data

Two small files made from OpenStreetMap once a day, for apps that help a driver:

| File | Content |
| --- | --- |
| `roads.bin` | Main roads: number of lanes, turn arrows, bridges, tunnels |
| `rules.bin` | Wrong ends of one-way streets, forbidden turns, no stopping or parking, traffic lights |

Both are cut into cells of 0.04 degrees with a checksum each. An app reads the first bytes once a day, compares the checksums
and fetches only the cells that changed, with range requests. The layout is described in `cells.py`, the content in `pack.py`
and `rules.py`.

`check.py` refuses a file that is damaged, older than the published one, or lost too much. The run fails then and the files of
the day before stay online. `history.csv` has one line per file and day.

**Incomplete and without any warranty.** Many signs are missing, above all those about parking. What is on the road counts,
never this data.

## License

Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), available under the
[Open Database License](https://opendatacommons.org/licenses/odbl/1-0/). The files here are derived from it and available under
the same license. `parking_vn.json` is copied from public notices of the authorities, each entry names its document.
