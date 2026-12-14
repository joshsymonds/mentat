// Reserve malformed suffixes too. Namespace membership never grants admission.
export function isReservedHouseSession(sessionId: string): boolean {
  return sessionId.startsWith('voice-house-v1-');
}

export interface HouseAdmission {
  readonly version: 'house-v1';
  readonly interactionId: string;
  readonly room: `house-v1-${string}`;
  readonly participant: `adapter-${string}`;
  readonly sessionId: `voice-house-v1-${string}`;
  readonly satellite: string;
  readonly device: string;
  readonly area: string;
  readonly surface: 'home-assistant';
  readonly approval: 'household';
}

export interface HouseDispatch {
  readonly admission: HouseAdmission;
  readonly text: string;
}
