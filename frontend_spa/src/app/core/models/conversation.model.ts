export interface Conversation {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface Message {
  id: string;
  conversation_id: string;
  role: 'user' | 'assistant';
  content: string;
  sources?: MessageSource[];
  images?: string[];
  audio_path?: string;
  created_at: string;
  status?: 'generating' | 'completed' | 'error';
  search_queries?: string[];
  graph_data?: any;
}

export interface MessageSource {
  /** Passage number the model cites as [n] (absent on web and pre-010 sources). */
  citation?: number;
  chunk_id?: string;
  chunk_ids?: string[];
  document: string;
  document_id?: string;
  page_number?: number;
  start_time?: number;
  end_time?: number;
  text: string;
  file_type?: string;
  youtube_url?: string;
  score: number;
  location?: string;
  metadata?: any;
  type?: 'chunk' | 'context' | 'graph_node' | 'graph_chunk' | 'web';
}

export interface ConversationDetail {
  conversation: Conversation;
  messages: Message[];
  related_document_ids: string[];
}
