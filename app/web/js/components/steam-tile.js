import { S } from "../core/strings.js";

export const STEAM_LOGIN_ID = "sys:steam-login";

export function steamLoginTile(base) {
  return { ...base, id: STEAM_LOGIN_ID, title: S.stSignInTitle, icon: "steam", note: S.stSignInHint, mainLabel: S.acLoginSignIn };
}

export function withSteamLoginTile(list, signedOut, base) {
  return signedOut ? [steamLoginTile(base), ...list] : [...list];
}
