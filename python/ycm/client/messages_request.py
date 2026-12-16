# Copyright (C) 2017 YouCompleteMe contributors
#
# This file is part of YouCompleteMe.
#
# YouCompleteMe is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# YouCompleteMe is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with YouCompleteMe.  If not, see <http://www.gnu.org/licenses/>.

from collections.abc import Callable
from typing import Protocol

from ycm.client.base_request import BaseRequest, BuildRequestData
from ycm.vimsupport import PostVimMessage

import logging

_logger = logging.getLogger( __name__ )

# Looooong poll
TIMEOUT_SECONDS = 60


class MessageHandler( Protocol ):
  def UpdateWithNewDiagnosticsForFile(
      self,
      filepath: str,
      diagnostics: object ) -> None:
    ...


  def UpdateWorkDoneProgress( self, progress: object ) -> None:
    ...


  def ClearWorkDoneProgress( self, cleanup: object ) -> None:
    ...


class MessagesPoll( BaseRequest ):
  def __init__( self, buffer_number: int ) -> None:
    super().__init__()
    self._request_data = BuildRequestData( buffer_number )
    self._response_future = None
    self._on_response: Callable[ [ 'MessagesPoll' ], None ] | None = None


  def Start(
      self,
      on_response: Callable[ [ 'MessagesPoll' ], None ] | None = None
  ) -> None:
    if self._response_future is not None:
      return

    if on_response is not None:
      self._on_response = on_response
    notify = self._on_response
    self._response_future = self.PostDataToHandlerAsync(
      self._request_data,
      'receive_messages',
      timeout = TIMEOUT_SECONDS,
      decode_response = notify is not None )

    if notify is not None:
      def OnDone( _future: object ) -> None:
        notify( self )
      self._response_future.add_done_callback( OnDone )


  def Poll(
      self,
      message_handler: MessageHandler
  ) -> tuple[ bool, bool ]:
    """This should be called regularly to check for new messages in this buffer.
    Returns whether Poll should be called again and whether messages were
    consumed."""

    if self._response_future is None:
      # First poll
      self.Start()
      return ( True, False )

    if not self._response_future.done():
      # Nothing yet...
      return ( True, False )

    poll_again, messages_consumed = self.ConsumeResponse( message_handler )
    if poll_again:
      self.Start()

    return ( poll_again, messages_consumed )


  def ConsumeResponse(
      self,
      message_handler: MessageHandler
  ) -> tuple[ bool, bool ]:
    assert self._response_future is not None
    response = self.HandleFuture(
      self._response_future,
      display_message = False,
      response_is_decoded = self._on_response is not None )
    poll_again = (
      response is not None and _HandlePollResponse( response, message_handler )
    )
    self._response_future = None
    return (
      poll_again,
      isinstance( response, list ) and bool( response )
    )


def _HandlePollResponse( response: object,
                         message_handler: MessageHandler ) -> bool:
  if isinstance( response, list ):
    for notification in response:
      if 'message' in notification:
        PostVimMessage( notification[ 'message' ],
                        warning = False,
                        truncate = True )
      elif 'diagnostics' in notification:
        message_handler.UpdateWithNewDiagnosticsForFile(
          notification[ 'filepath' ],
          notification[ 'diagnostics' ] )
      elif 'work_done_progress' in notification:
        message_handler.UpdateWorkDoneProgress(
          notification[ 'work_done_progress' ] )
      elif 'work_done_progress_cleanup' in notification:
        message_handler.ClearWorkDoneProgress(
          notification[ 'work_done_progress_cleanup' ] )
  elif response is False:
    # Don't keep polling for this file
    return False
  # else any truthy response means "nothing to see here; poll again in a
  # while"

  # Start the next poll (only if the last poll didn't raise an exception)
  return True
