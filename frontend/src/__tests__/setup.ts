import { afterEach } from "vitest";
import { enableAutoUnmount } from "@vue/test-utils";

// Unmount every wrapper after each test so teleported Reka dialogs never
// re-render after jsdom is torn down.
enableAutoUnmount(afterEach);

// jsdom has no canvas; charts degrade to their empty state instead of logging "Not implemented".
HTMLCanvasElement.prototype.getContext = (() => null) as unknown as HTMLCanvasElement["getContext"];
