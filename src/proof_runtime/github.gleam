import gleam/bit_array
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode.{type Decoder}
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import gleam/string_tree.{type StringTree}

pub type Config {
  Config(
    supervisor: String,
    owner: String,
    repo: String,
    actor: String,
    key_file: String,
    notification_key_file: Option(String),
    writes: Bool,
    api: String,
  )
}

pub type Request {
  Categories
  Discussions(Option(String))
  Thread(Int)
  Comments(Int, Option(String))
  Replies(Int, String, Option(String))
  Notifications(Int)
  Create(String, String, String, String)
  Comment(Int, Option(String), String, String)
}

pub type Item {
  Item(
    id: String,
    number: Int,
    database_id: Int,
    parent_id: Option(String),
    writer: String,
    title: String,
    body: String,
    url: String,
    created_at: String,
    updated_at: String,
    has_replies: Bool,
  )
}

pub type Notice {
  Notice(
    id: String,
    repository: String,
    public: Bool,
    kind: String,
    reason: String,
    title: String,
    url: String,
    updated_at: String,
  )
}

pub type Reply {
  CategoriesFound(List(#(String, String)))
  Items(List(Item), Option(String))
  NoticesFound(List(Notice), Bool, Int)
  Posted(Item)
  NotSent(String)
}

@external(erlang, "proof_provider_ffi", "utc_second")
pub fn stamp(millis: Int) -> String

pub fn marker(id: String) -> String {
  "<!-- pnp-discussion:" <> id <> " -->"
}

pub fn request(config: Config, request: Request) -> Result(Reply, String) {
  case request {
    Categories -> {
      use #(_, categories) <- result.try(categories(config))
      Ok(CategoriesFound(list.map(categories, fn(category) {
        #(category.slug, category.name)
      })))
    }
    Discussions(after) -> discussions(config, after)
    Thread(number) -> {
      use #(_, item) <- result.try(thread(config, number))
      Ok(Items([item], None))
    }
    Comments(number, after) -> comments(config, number, after)
    Replies(number, id, after) -> replies(config, number, id, after)
    Notifications(page) -> notifications(config, page)
    Create(slug, title, body, key) -> {
      use _ <- preflight(write_enabled(config, key))
      create(config, slug, title, with_marker(body, key), key)
    }
    Comment(number, parent, body, key) -> {
      use _ <- preflight(write_enabled(config, key))
      add_comment(config, number, parent, with_marker(body, key), key)
    }
  }
}

// Only use this around checks that cannot send a mutation. A failed mutation
// acknowledgement stays ambiguous regardless of its error text.
fn preflight(check: Result(a, String), send: fn(a) -> Result(Reply, String)) {
  case check {
    Ok(value) -> send(value)
    Error(reason) -> Ok(NotSent(reason))
  }
}

fn with_marker(body: String, key: String) -> String {
  body <> "\n\n" <> marker(key)
}

fn write_enabled(config: Config, key: String) -> Result(Nil, String) {
  case config.writes, config.actor == "" {
    False, _ -> Error("GitHub Discussion writes are disabled")
    _, True -> Error("GitHub Discussion writes require an actor")
    True, False ->
      require(
        string.byte_size(key) == 64 && lower_hex(bit_array.from_string(key)),
        "GitHub Discussion effect key is invalid",
      )
  }
}

fn lower_hex(bytes: BitArray) -> Bool {
  case bytes {
    <<>> -> True
    <<c, rest:bytes>> if c >= 48 && c <= 57 || c >= 97 && c <= 102 ->
      lower_hex(rest)
    _ -> False
  }
}

const page_size = 20

const category_limit = 25

const notice_page_size = 50

const max_graphql_int = 2_147_483_647

const invalid_response = "GitHub returned an invalid Discussions result"

fn require(condition: Bool, message: String) -> Result(Nil, String) {
  case condition {
    True -> Ok(Nil)
    False -> Error(message)
  }
}

fn valid_number(number: Int) -> Bool {
  number > 0 && number <= max_graphql_int
}

fn valid_id(id: String) -> Bool {
  id != "" && string.byte_size(id) <= 512
}

fn valid_cursor(after: Option(String)) -> Bool {
  case after {
    None -> True
    Some(cursor) -> cursor != "" && string.byte_size(cursor) <= 2048
  }
}

fn repo_variables(config: Config) -> List(#(String, json.Json)) {
  [#("owner", json.string(config.owner)), #("repo", json.string(config.repo))]
}

fn same_case_insensitive(left: String, right: String) -> Bool {
  left == right || string.lowercase(left) == string.lowercase(right)
}

fn matches_repository(config: Config, name: String) -> Bool {
  same_case_insensitive(name, config.owner <> "/" <> config.repo)
}

fn validated(value: a, condition: Bool, expected: String) -> Decoder(a) {
  case condition {
    True -> decode.success(value)
    False -> decode.failure(value, expected: expected)
  }
}

fn repository(config: Config, decoder: Decoder(a)) -> Decoder(a) {
  decode.field("repository", {
    use name <- decode.field("nameWithOwner", decode.string)
    use value <- decode.then(decoder)
    validated(value, matches_repository(config, name), "configured repository")
  }, decode.success)
}

fn authorized_viewer(config: Config, decoder: Decoder(a)) -> Decoder(a) {
  use login <- decode.then(decode.at(["viewer", "login"], nonempty()))
  use result <- decode.then(decoder)
  validated(result, same_case_insensitive(login, config.actor), "configured GitHub actor")
}

fn graphql(
  config: Config,
  operation: String,
  query: String,
  variables: List(#(String, json.Json)),
  data: Decoder(a),
) -> Result(a, String) {
  let payload =
    json.object([
      #("operationName", json.string(operation)),
      #("query", json.string(query)),
      #("variables", json.object(variables)),
    ])
    |> json.to_string_tree
  use body <- result.try(graphql_post(config.api, config.key_file, payload))
  decode_response(body, {
    use errors <- decode.optional_field("errors", [], decode.list(decode.dynamic))
    use value <- decode.field("data", data)
    validated(value, errors == [], "successful GraphQL result")
  })
}

fn decode_response(body: BitArray, decoder: Decoder(a)) -> Result(a, String) {
  use data <- result.try(decode_json(body) |> result.replace_error(invalid_response))
  decode.run(data, decoder) |> result.replace_error(invalid_response)
}

fn page(
  node: Decoder(a),
  limit: Int,
  after: Option(String),
) -> Decoder(#(List(a), Option(String))) {
  use nodes <- decode.field("nodes", decode.list(node))
  use #(more, cursor) <- decode.field("pageInfo", {
    use more <- decode.field("hasNextPage", decode.bool)
    use cursor <- decode.field("endCursor", decode.optional(decode.string))
    decode.success(#(more, cursor))
  })
  let next = case more {
    True -> cursor
    False -> None
  }
  validated(
    #(nodes, next),
    list.length(nodes) <= limit
      && { !more || nodes != [] && cursor != None && cursor != after
      && valid_cursor(cursor) },
    "bounded GraphQL page with advancing cursor",
  )
}

type Category {
  Category(id: String, name: String, slug: String)
}

fn categories(config: Config) -> Result(#(String, List(Category)), String) {
  graphql(
    config,
    "PnpCategories",
    categories_query,
    repo_variables(config),
    authorized_viewer(config, repository(config, {
      use id <- decode.field("id", node_id())
      use #(categories, next) <- decode.field(
        "discussionCategories",
        page(category(), category_limit, None),
      )
      validated(#(id, categories), next == None, "complete category list")
    })),
  )
}

fn category() -> Decoder(Category) {
  use id <- decode.field("id", node_id())
  use name <- decode.field("name", nonempty())
  use slug <- decode.field("slug", nonempty())
  decode.success(Category(id, name, slug))
}

fn nonempty() -> Decoder(String) {
  use value <- decode.then(decode.string)
  validated(value, value != "", "nonempty string")
}

fn node_id() -> Decoder(String) {
  use id <- decode.then(decode.string)
  validated(id, valid_id(id), "GitHub node ID")
}

type DiscussionRef {
  DiscussionRef(id: String, number: Int, repository: String)
}

fn discussion_ref() -> Decoder(DiscussionRef) {
  use id <- decode.field("id", node_id())
  use number <- decode.field("number", decode.int)
  use repository <- decode.then(decode.at(["repository", "nameWithOwner"], nonempty()))
  validated(
    DiscussionRef(id, number, repository),
    valid_number(number),
    "positive discussion number",
  )
}

fn same_discussion(left: DiscussionRef, right: DiscussionRef) -> Bool {
  left.id == right.id
    && left.number == right.number
    && same_case_insensitive(left.repository, right.repository)
}

fn discussion_in(config: Config, reference: DiscussionRef, number: Int) -> Bool {
  reference.number == number && matches_repository(config, reference.repository)
}

type Content {
  Content(
    writer: String,
    database_id: Int,
    body: String,
    url: String,
    created_at: String,
    revised_at: String,
  )
}

fn content() -> Decoder(Content) {
  use author <- decode.field("author", decode.optional(decode.field(
    "login",
    nonempty(),
    decode.success,
  )))
  use database_id <- decode.field("databaseId", decode.optional(decode.int))
  use body <- decode.field("body", decode.string)
  use url <- decode.field("url", nonempty())
  use created_at <- decode.field("createdAt", nonempty())
  use edited_at <- decode.field("lastEditedAt", decode.optional(nonempty()))
  decode.success(Content(
    option.unwrap(author, ""),
    option.unwrap(database_id, 0),
    body,
    url,
    created_at,
    option.unwrap(edited_at, created_at),
  ))
}

fn make_item(
  content: Content,
  id: String,
  number: Int,
  title: String,
  parent_id: Option(String),
  has_replies: Bool,
) -> Item {
  Item(
    id:,
    number:,
    database_id: content.database_id,
    parent_id:,
    writer: content.writer,
    title:,
    body: content.body,
    url: content.url,
    created_at: content.created_at,
    updated_at: content.revised_at,
    has_replies:,
  )
}

fn has_replies(field: String) -> Decoder(Bool) {
  use count <- decode.then(decode.at([field, "totalCount"], decode.int))
  validated(count > 0, count >= 0, "nonnegative connection count")
}

fn discussion(config: Config) -> Decoder(#(DiscussionRef, Item)) {
  use reference <- decode.then(discussion_ref())
  use content <- decode.then(content())
  use title <- decode.field("title", decode.string)
  use has_comments <- decode.then(has_replies("comments"))
  let item = make_item(content, reference.id, reference.number, title, None, has_comments)
  validated(
    #(reference, item),
    matches_repository(config, reference.repository),
    "discussion in configured repository",
  )
}

fn comment(reference: DiscussionRef, expected_parent: Option(String)) -> Decoder(Item) {
  use id <- decode.field("id", node_id())
  use actual <- decode.field("discussion", discussion_ref())
  use parent <- decode.field("replyTo", decode.optional(decode.field(
    "id",
    node_id(),
    decode.success,
  )))
  use content <- decode.then(content())
  use has_replies <- decode.then(has_replies("replies"))
  let item = make_item(content, id, reference.number, "", parent, has_replies)
  validated(
    item,
    same_discussion(actual, reference) && parent == expected_parent && parent != Some(id),
    "comment in bound discussion and parent",
  )
}

fn discussions(config: Config, after: Option(String)) -> Result(Reply, String) {
  use _ <- result.try(require(valid_cursor(after), "GitHub page cursor is invalid"))
  use #(items, next) <- result.try(graphql(
    config,
    "PnpDiscussions",
    discussions_query,
    [#("after", json.nullable(after, json.string)), ..repo_variables(config)],
    repository(config, decode.field(
      "discussions",
      page(decode.map(discussion(config), fn(row) { row.1 }), page_size, after),
      decode.success,
    )),
  ))
  Ok(Items(items, next))
}

fn thread(config: Config, number: Int) -> Result(#(DiscussionRef, Item), String) {
  use _ <- result.try(require(valid_number(number), "GitHub discussion number is invalid"))
  graphql(
    config,
    "PnpThread",
    thread_query,
    [#("number", json.int(number)), ..repo_variables(config)],
    authorized_viewer(config, repository(config, decode.field("discussion", {
      use #(reference, item) <- decode.then(discussion(config))
      validated(#(reference, item), reference.number == number, "requested discussion number")
    }, decode.success))),
  )
}

fn comments(config: Config, number: Int, after: Option(String)) -> Result(Reply, String) {
  use _ <- result.try(require(
    valid_number(number) && valid_cursor(after),
    "GitHub comments page is invalid",
  ))
  let variables = [
    #("number", json.int(number)),
    #("after", json.nullable(after, json.string)),
    ..repo_variables(config)
  ]
  graphql(config, "PnpComments", comments_query, variables, repository(
    config,
    decode.field("discussion", {
      use reference <- decode.then(discussion_ref())
      use #(items, next) <- decode.field("comments", page(comment(reference, None), page_size, after))
      validated(Items(items, next), discussion_in(config, reference, number), "comments in requested discussion")
    }, decode.success),
  ))
}

type Target {
  Target(discussion: DiscussionRef, id: String, root: Option(String))
}

fn comment_target(config: Config, number: Int, requested: String) -> Decoder(Target) {
  use id <- decode.field("id", node_id())
  use reference <- decode.field("discussion", discussion_ref())
  use parent <- decode.field("replyTo", decode.optional({
    use root_id <- decode.field("id", node_id())
    use root_ref <- decode.field("discussion", discussion_ref())
    use grandparent <- decode.field("replyTo", decode.optional(decode.dynamic))
    validated(
      root_id,
      grandparent == None && root_id != id && same_discussion(root_ref, reference),
      "root comment in the same discussion",
    )
  }))
  validated(
    Target(reference, id, parent),
    requested == id && discussion_in(config, reference, number),
    "reply target in requested discussion",
  )
}

type ReplyPage {
  RootPage(discussion: DiscussionRef, items: List(Item), next: Option(String))
  NestedPage(discussion: DiscussionRef, root: String)
}

fn replies(
  config: Config,
  number: Int,
  id: String,
  after: Option(String),
) -> Result(Reply, String) {
  use _ <- result.try(require(
    valid_number(number) && valid_id(id) && valid_cursor(after),
    "GitHub replies page is invalid",
  ))
  case after {
    None -> {
      use first <- result.try(reply_page(config, number, id, after))
      case first {
        RootPage(_, items, next) -> Ok(Items(items, next))
        NestedPage(reference, root) -> root_page(config, reference, root, after)
      }
    }
    Some(_) -> {
      // A cursor belongs to the root's replies, not to the requested child.
      // Resolve the relationship before sending a cursor to any connection.
      use target <- result.try(read_target(config, number, id))
      root_page(config, target.discussion, option.unwrap(target.root, id), after)
    }
  }
}

fn root_page(
  config: Config,
  reference: DiscussionRef,
  root: String,
  after: Option(String),
) -> Result(Reply, String) {
  use page <- result.try(reply_page(config, reference.number, root, after))
  case page {
    RootPage(actual, items, next) -> {
      use _ <- result.try(require(same_discussion(actual, reference), invalid_response))
      Ok(Items(items, next))
    }
    NestedPage(..) -> Error(invalid_response)
  }
}

fn reply_page(config: Config, number: Int, id: String, after: Option(String)) -> Result(ReplyPage, String) {
  graphql(
    config,
    "PnpReplies",
    replies_query,
    [#("id", json.string(id)), #("after", json.nullable(after, json.string))],
    decode.field("node", {
      use target <- decode.then(comment_target(config, number, id))
      case target.root {
        Some(root) -> decode.success(NestedPage(target.discussion, root))
        None -> {
          use #(items, next) <- decode.field("replies", page(
            comment(target.discussion, Some(target.id)),
            page_size,
            after,
          ))
          decode.success(RootPage(target.discussion, items, next))
        }
      }
    }, decode.success),
  )
}

fn create(config: Config, slug: String, title: String, body: String, key: String) -> Result(Reply, String) {
  use #(repo_id, categories) <- preflight(categories(config))
  case list.filter(categories, fn(category) { category.slug == slug }) {
    [category] -> {
      let variables = [#("input", json.object([
        #("repositoryId", json.string(repo_id)),
        #("categoryId", json.string(category.id)),
        #("title", json.string(title)),
        #("body", json.string(body)),
        #("clientMutationId", json.string(key)),
      ]))]
      graphql(config, "PnpCreate", create_query, variables, decode.field(
        "createDiscussion",
        {
          use receipt <- decode.field("clientMutationId", decode.string)
          use #(item, category_id, actual_slug) <- decode.field("discussion", {
            use #(_, item) <- decode.then(discussion(config))
            use id <- decode.then(decode.at(["category", "id"], node_id()))
            use slug <- decode.then(decode.at(["category", "slug"], nonempty()))
            decode.success(#(item, id, slug))
          })
          validated(
            Posted(item),
            confirmed(item, config, body) && receipt == key && item.title == title
              && category_id == category.id && actual_slug == category.slug,
            "confirmed discussion creation in selected category",
          )
        },
        decode.success,
      ))
    }
    _ -> Ok(NotSent("GitHub Discussion category slug did not resolve uniquely"))
  }
}

fn read_target(config: Config, number: Int, id: String) -> Result(Target, String) {
  graphql(
    config,
    "PnpReplyTarget",
    reply_target_query,
    [#("id", json.string(id))],
    decode.field("node", comment_target(config, number, id), decode.success),
  )
}

fn checked_parent(config: Config, reference: DiscussionRef, parent: Option(String)) -> Result(Option(String), String) {
  case parent {
    None -> Ok(None)
    Some(id) -> {
      use _ <- result.try(require(valid_id(id), "GitHub reply node ID is invalid"))
      use target <- result.try(read_target(config, reference.number, id))
      use _ <- result.try(require(same_discussion(target.discussion, reference), invalid_response))
      Ok(Some(option.unwrap(target.root, target.id)))
    }
  }
}

fn add_comment(config: Config, number: Int, parent: Option(String), body: String, key: String) -> Result(Reply, String) {
  use #(reference, _) <- preflight(thread(config, number))
  use parent <- preflight(checked_parent(config, reference, parent))
  let input = [
    #("discussionId", json.string(reference.id)),
    #("body", json.string(body)),
    #("clientMutationId", json.string(key)),
  ]
  let input = case parent {
    Some(id) -> [#("replyToId", json.string(id)), ..input]
    None -> input
  }
  graphql(config, "PnpComment", comment_query, [#("input", json.object(input))], decode.field(
    "addDiscussionComment",
    {
      use receipt <- decode.field("clientMutationId", decode.string)
      use item <- decode.field("comment", comment(reference, parent))
      validated(Posted(item), confirmed(item, config, body) && receipt == key, "confirmed discussion comment")
    },
    decode.success,
  ))
}

fn confirmed(item: Item, config: Config, body: String) -> Bool {
  item.database_id > 0 && same_case_insensitive(item.writer, config.actor) && item.body == body
}

fn notifications(config: Config, page: Int) -> Result(Reply, String) {
  case config.notification_key_file {
    None -> Error("GitHub notification credential is not configured")
    Some(key_file) -> {
      use #(body, more, interval) <- result.try(notifications_get(config.api, key_file, page))
      use notices <- result.try(decode_response(body, decode.list(notice())))
      use _ <- result.try(require(list.length(notices) <= notice_page_size, invalid_response))
      Ok(NoticesFound(notices, more, interval))
    }
  }
}

fn notice() -> Decoder(Notice) {
  use id <- decode.field("id", nonempty())
  use repository <- decode.then(decode.at(["repository", "full_name"], nonempty()))
  use private <- decode.then(decode.at(["repository", "private"], decode.bool))
  use kind <- decode.then(decode.at(["subject", "type"], nonempty()))
  use title <- decode.then(decode.at(["subject", "title"], decode.string))
  use url <- decode.then(decode.at(["subject", "url"], decode.optional(decode.string)))
  use reason <- decode.field("reason", nonempty())
  use updated_at <- decode.field("updated_at", nonempty())
  let url = case kind, url {
    "Discussion", Some(url) -> notice_url(url, repository)
    _, _ -> ""
  }
  decode.success(Notice(id, repository, !private, kind, reason, title, url, updated_at))
}

// The subject URL is display data, never a new request endpoint. Only a
// canonical Discussion link for the notification's own repository survives.
fn notice_url(url: String, repository: String) -> String {
  case string.split(url, "/") {
    ["https:", "", "api.github.com", "repos", owner, repo, "discussions", number]
    | ["https:", "", "github.com", owner, repo, "discussions", number] -> {
      case string.byte_size(number) <= 10 && valid_segment(owner) && valid_segment(repo) {
        False -> ""
        True -> {
          let name = owner <> "/" <> repo
          case int.parse(number) {
            Ok(n) if n > 0 && n <= max_graphql_int -> {
              case int.to_string(n) == number && same_case_insensitive(name, repository) {
                True -> "https://github.com/" <> name <> "/discussions/" <> number
                False -> ""
              }
            }
            _ -> ""
          }
        }
      }
    }
    _ -> ""
  }
}

fn valid_segment(segment: String) -> Bool {
  segment != "" && segment != "." && segment != ".."
  && segment_bytes(bit_array.from_string(segment))
}

fn segment_bytes(bytes: BitArray) -> Bool {
  case bytes {
    <<>> -> True
    <<c, rest:bytes>> if c >= 48 && c <= 57 || c >= 65 && c <= 90
      || c >= 97 && c <= 122 || c == 45 || c == 46 || c == 95 -> segment_bytes(rest)
    _ -> False
  }
}

@external(erlang, "proof_provider_ffi", "github_graphql")
fn graphql_post(origin: String, key_file: String, payload: StringTree) -> Result(BitArray, String)

@external(erlang, "proof_provider_ffi", "github_notifications")
fn notifications_get(origin: String, key_file: String, page: Int) -> Result(#(BitArray, Bool, Int), String)

@external(erlang, "proof_provider_ffi", "decode_json")
fn decode_json(body: BitArray) -> Result(Dynamic, String)

const categories_query = "query PnpCategories($owner: String!, $repo: String!) {
  viewer { login }
  repository(owner: $owner, name: $repo) {
    id nameWithOwner
    discussionCategories(first: 25) { nodes { id name slug } pageInfo { hasNextPage endCursor } }
  }
}"

const discussions_query = "query PnpDiscussions($owner: String!, $repo: String!, $after: String) {
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    discussions(first: 20, after: $after, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        id number databaseId title body url createdAt lastEditedAt author { login }
        repository { nameWithOwner } comments(first: 1) { totalCount }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}"

const thread_query = "query PnpThread($owner: String!, $repo: String!, $number: Int!) {
  viewer { login }
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    discussion(number: $number) {
      id number databaseId title body url createdAt lastEditedAt author { login }
      repository { nameWithOwner } comments(first: 1) { totalCount }
    }
  }
}"

const comments_query = "query PnpComments($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    discussion(number: $number) {
      id number repository { nameWithOwner }
      comments(first: 20, after: $after) {
        nodes {
          id databaseId body url createdAt lastEditedAt author { login }
          discussion { id number repository { nameWithOwner } }
          replyTo { id } replies(first: 1) { totalCount }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"

const replies_query = "query PnpReplies($id: ID!, $after: String) {
  node(id: $id) { ... on DiscussionComment {
    id discussion { id number repository { nameWithOwner } }
    replyTo { id discussion { id number repository { nameWithOwner } } replyTo { id } }
    replies(first: 20, after: $after) {
      nodes {
        id databaseId body url createdAt lastEditedAt author { login }
        discussion { id number repository { nameWithOwner } }
        replyTo { id } replies(first: 1) { totalCount }
      }
      pageInfo { hasNextPage endCursor }
    }
  } }
}"

const reply_target_query = "query PnpReplyTarget($id: ID!) {
  node(id: $id) { ... on DiscussionComment {
    id discussion { id number repository { nameWithOwner } }
    replyTo { id discussion { id number repository { nameWithOwner } } replyTo { id } }
  } }
}"

const create_query = "mutation PnpCreate($input: CreateDiscussionInput!) {
  createDiscussion(input: $input) {
    clientMutationId
    discussion {
      id number databaseId title body url createdAt lastEditedAt author { login }
      repository { nameWithOwner } category { id slug } comments(first: 1) { totalCount }
    }
  }
}"

const comment_query = "mutation PnpComment($input: AddDiscussionCommentInput!) {
  addDiscussionComment(input: $input) {
    clientMutationId
    comment {
      id databaseId body url createdAt lastEditedAt author { login }
      discussion { id number repository { nameWithOwner } }
      replyTo { id } replies(first: 1) { totalCount }
    }
  }
}"
