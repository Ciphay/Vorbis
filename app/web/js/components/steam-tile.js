// Until Steam is signed in there are no games, and the only place to sign in is Settings › Connected accounts. So the games row starts with a
// block that has the Steam logo (white, like every icon) and opens the sign-in modal (components/steam-login.js).
import { S } from "../core/strings.js";

export const STEAM_LOGIN_ID = "sys:steam-login";

export function steamLoginTile(base) {
  return { ...base, id: STEAM_LOGIN_ID, title: S.stSignInTitle, icon: "steam", note: S.stSignInHint, mainLabel: S.acLoginSignIn };
}

// signedOut true: the block at the front; otherwise the list as it is (a new list, the caller's is not changed)
export function withSteamLoginTile(list, signedOut, base) {
  return signedOut ? [steamLoginTile(base), ...list] : [...list];
}
