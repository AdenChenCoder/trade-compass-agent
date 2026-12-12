const database = 'compass-bot-drafts';
const store = 'attachments';

export async function transactBotDraft<T>(mode: IDBTransactionMode, action: (entries: IDBObjectStore, result: (value: T) => void) => void): Promise<T> {
  const opened = await new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(database, 1);
    request.onupgradeneeded = () => request.result.createObjectStore(store);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  try {
    return await new Promise<T>((resolve, reject) => {
      const transaction = opened.transaction(store, mode);
      let value: T;
      transaction.oncomplete = () => resolve(value);
      transaction.onabort = () => reject(transaction.error);
      action(transaction.objectStore(store), result => { value = result; });
    });
  } finally {
    opened.close();
  }
}
