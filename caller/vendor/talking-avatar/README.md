# Talking Avatar self-hosted subset

Browser-side 3D talking avatar used by the NostLink caller page. It is a vendored subset of
[`interviewflowai/talking-avatar`](https://github.com/interviewflowai/talking-avatar) at commit
`489c0b820b15498d2a0084ed477d11a5aadb8cd0` (package version `0.3.2`).

No server component is required: the library runs fully in the browser and makes no network requests
except for the two asset URLs the caller page passes explicitly (`viseme-model.bin` and `female.glb`).
Both are served from this directory; the upstream jsDelivr / `avatars.talking-avatar.dev` defaults are
never used by `caller/index.html`.

## Files

| File | Source | SHA-256 |
| --- | --- | --- |
| `talking-avatar.bundle.js` | `esbuild src/index.ts --bundle --format=esm --minify --target=es2022 --define:__VERSION__='"0.3.2"'` (bundles three.js r186) | `327233ddd1771296bac6367b0f91451d47a397a0b917b66e877602a6aee4238a` |
| `viseme-model.bin` | upstream `model/viseme-model.bin` | `f1cdf2b76b9f2da8730b1d3e47d7e05a2b79c9b92d00dd00c595d64e471f419c` |
| `female.glb` | upstream `avatars/female.glb` (Microsoft Rocketbox "Business female 04") | `0698f2d091c25d6d78135447024b41770556348bb19b88f14aecac44d1e67165` |

Build steps (Node 24, npm 11): `npm ci`, `npm test` (16/16 pass), `npm run typecheck`,
`npm run build`, then the esbuild command above. `male.glb` and the upstream generated/animal CDN
avatars were not vendored because the caller does not use them.

## License and attribution

- **SDK and lip-sync model:** MIT License, Copyright (c) 2026 InterviewFlowAI — see `LICENSE`.
- **Built-in avatars (`female.glb`):** from the Microsoft Rocketbox avatar library, converted to GLB
  with Oculus visemes/ARKit blend shapes kept; MIT License, Copyright (c) 2020 Microsoft — see
  `LICENSE-avatars`.
- **three.js (bundled into `talking-avatar.bundle.js`):** MIT License, Copyright (c) 2010-2026
  three.js authors — see `LICENSE-three`.

The MIT attribution obligations are met by keeping these copyright and permission notices with the
vendored files. Upstream credits LibriTTS-R (CC BY 4.0) and the Montreal Forced Aligner for training
the viseme model; the distributed weights themselves are MIT. Full upstream CREDITS are in the
repository README at the pinned commit.

## Failure handling in the caller

The page preflights WebGL 2, `viseme-model.bin` and `talking-avatar.bundle.js` before mounting, and
`TalkingAvatar.ready` must resolve before `has-avatar3d` is set. Any failure (missing asset, no WebGL
2, GLB load error, audio attach error) keeps the existing AI-labelled orb / server placeholder video
and the `<audio>` fallback, and never blocks the call.
