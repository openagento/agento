import { notifications } from "@mantine/notifications";

/** The one way a panel screen tells the user the result of an action: a toast (red for a failure). */
export function notify(message: string, tone: "info" | "error" = "info") {
  notifications.show(tone === "error" ? { color: "red", message } : { message });
}
