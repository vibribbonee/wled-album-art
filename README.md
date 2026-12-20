<img src="https://raw.githubusercontent.com/vibribbonee/wled-album-art/main/custom_components/wled_album_art/brand/icon.png" alt="" width="64" height="64" align="right">

# Music Artwork Lighting

Shows the album cover of what's playing on a WLED matrix and colors the room's lights to match.

[![Add to Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=vibribbonee&repository=wled-album-art&category=integration)

![A cover on a 16×16 matrix, and the room lights in its colors](https://raw.githubusercontent.com/vibribbonee/wled-album-art/main/docs/colors.jpg)

## What you get

- **The cover on a WLED matrix**, still or animated, with fit and transition choices.
- **Room lights in the cover's colors**, with or without a matrix.
- **Better covers**: missing or animated covers found online, or your own image pinned to an album or track.
- **A cover image and palette** for dashboards, no lights needed.
- **Several players** in priority order, and a choice of what happens when the music stops.

## Setup

1. Install with the button above and restart Home Assistant.
2. **Settings → Devices & services → Add integration → Music Artwork Lighting.** Pick a media player.
3. Pick room lights and, if you have one, a WLED matrix. The matrix needs WLED 0.16 with the Image effect. Use one entry per matrix.

**Automatic control** pauses everything; **Matrix artwork** off keeps only the room colors.

## Online covers

Online search sends the title, artist and album to the services you choose: MusicBrainz with Cover Art Archive, Deezer, Apple Music (animated covers), Last.fm (needs a Pro API key) or TheAudioDB. Turn off **Search online for cover art** to use only your players' artwork.

[Dashboard examples, tuning and troubleshooting](https://github.com/vibribbonee/wled-album-art/blob/main/docs/guide.md) · [Changelog](CHANGELOG.md)

## License

[MIT](https://github.com/vibribbonee/wled-album-art/blob/main/LICENSE)
